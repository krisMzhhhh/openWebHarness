"""Full-duplex backpressured WebSocket reverse proxy under ``/u/<user>/``.

Contracts enforced here:
- Handshakes with DSH using the container's dial authority (``endpoint.authority``),
  distinct from the HTTP channel's browser ``Host`` authority.
- Never forwards the browser ``Origin`` header upstream (same-origin check has
  already passed at ``SameOriginMiddleware``).
- Enforces 16 MiB frame limit, bounded receive queue (64), write backpressure
  limit, ``FIRST_COMPLETED`` bidirectional teardown, and synchronous zero-``await``
  slot release in ``finally``.
"""

from __future__ import annotations

import asyncio

from fastapi import WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from websockets.asyncio.client import ClientConnection, connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.typing import Subprotocol

from app.config import Settings
from app.proxy.handshake import HandshakeError, HandshakeManager
from app.proxy.http_proxy import (
    build_upstream_raw_path,
    effective_browser_host,
    effective_proto,
)
from app.runtime.base import BackendError, Endpoint, StateStore

WS_MAX_MESSAGE_BYTES = 16 * 1024 * 1024  # [上游默认上限]
WS_MAX_QUEUE = 64
WS_WRITE_LIMIT = 64 * 1024

_ALLOWED_CLOSE_CODES = frozenset({1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011})


def _safe_close_code(code: int | None, default: int = 1000) -> int:
    if code is None:
        return default
    if code in _ALLOWED_CLOSE_CODES or 3000 <= code <= 4999:
        return code
    return default


async def _deny(websocket: WebSocket, status_code: int, detail: str) -> None:
    await websocket.send_denial_response(
        JSONResponse({"detail": detail}, status_code=status_code)
    )


class WsProxy:
    """Bidirectional WebSocket proxy with bounded frames and immediate cleanup."""

    def __init__(
        self,
        settings: Settings,
        handshake: HandshakeManager,
        state_store: StateStore,
        *,
        max_message_bytes: int = WS_MAX_MESSAGE_BYTES,
        max_queue: int = WS_MAX_QUEUE,
    ) -> None:
        if max_message_bytes < 1:
            raise ValueError("max_message_bytes must be >= 1")
        if max_queue < 1:
            raise ValueError("max_queue must be >= 1")
        self._settings = settings
        self._handshake = handshake
        self._state = state_store
        self._max_message_bytes = max_message_bytes
        self._max_queue = max_queue

    async def forward(
        self,
        websocket: WebSocket,
        user_id: str,
        path: str,
        endpoint: Endpoint,
    ) -> None:
        if not self._state.try_acquire(user_id):
            await websocket.accept()
            await websocket.close(code=1011, reason="too many concurrent connections")
            return

        released = False
        is_stream = False

        def _release_once() -> None:
            nonlocal released
            if not released:
                released = True
                if is_stream:
                    self._state.release_stream(user_id)
                else:
                    self._state.release(user_id)

        upstream: ClientConnection | None = None
        try:
            raw_path = build_upstream_raw_path(websocket.scope, user_id, path)
            host = f"[{endpoint.host}]" if ":" in endpoint.host else endpoint.host
            ws_url = f"ws://{host}:{endpoint.port}{raw_path.decode('latin-1')}"
            proto = effective_proto(self._settings, websocket.scope)
            browser_host = effective_browser_host(self._settings, websocket.headers, endpoint)

            try:
                cookie = await self._handshake.get_cookie(
                    user_id, endpoint, endpoint.authority, proto
                )
            except HandshakeError:
                await _deny(websocket, 502, "upstream handshake failed")
                return
            except BackendError:
                await _deny(websocket, 503, "upstream unavailable")
                return

            raw_subprotocols = websocket.headers.get("sec-websocket-protocol")
            subprotocols: list[Subprotocol] | None = None
            if raw_subprotocols:
                parsed = [
                    Subprotocol(item.strip())
                    for item in raw_subprotocols.split(",")
                    if item.strip()
                ]
                if parsed:
                    subprotocols = parsed

            async def _dial(cookie_value: str) -> ClientConnection:
                return await ws_connect(
                    ws_url,
                    additional_headers={
                        "Cookie": cookie_value,
                        "X-Forwarded-Proto": proto,
                        "X-Forwarded-Host": browser_host,
                    },
                    origin=None,
                    proxy=None,
                    subprotocols=subprotocols,
                    max_size=self._max_message_bytes,
                    max_queue=self._max_queue,
                    write_limit=WS_WRITE_LIMIT,
                )

            try:
                try:
                    upstream = await _dial(cookie)
                except InvalidStatus as exc:
                    if exc.response.status_code != 401:
                        raise
                    if self._handshake.is_in_cooldown(
                        user_id, endpoint.authority, endpoint.authority, proto, cookie
                    ):
                        raise
                    cookie = await self._handshake.get_cookie(
                        user_id,
                        endpoint,
                        endpoint.authority,
                        proto,
                        stale_cookie=cookie,
                    )
                    upstream = await _dial(cookie)
            except BackendError:
                await _deny(websocket, 503, "upstream unavailable")
                return
            except HandshakeError:
                await _deny(websocket, 502, "upstream handshake failed")
                return
            except (InvalidStatus, WebSocketException, OSError, TimeoutError):
                self._handshake.invalidate_runtime_ready(user_id)
                await _deny(websocket, 502, "upstream unavailable")
                return

            accepted_subprotocol = upstream.subprotocol
            await websocket.accept(subprotocol=accepted_subprotocol)
            self._state.convert_to_stream(user_id)
            is_stream = True
            await self._state.touch(user_id)

            client_disconnected = False
            client_close_code: int | None = None
            upstream_close_code: int | None = None

            async def _client_to_upstream() -> None:
                nonlocal client_disconnected, client_close_code
                assert upstream is not None
                try:
                    while True:
                        msg = await websocket.receive()
                        msg_type = msg["type"]
                        if msg_type == "websocket.disconnect":
                            client_disconnected = True
                            client_close_code = msg.get("code")
                            return
                        if msg_type == "websocket.receive":
                            text = msg.get("text")
                            data = msg.get("bytes")
                            if text is not None:
                                if len(text.encode("utf-8")) > self._max_message_bytes:
                                    client_close_code = 1009
                                    return
                                await upstream.send(text)
                            elif data is not None:
                                if len(data) > self._max_message_bytes:
                                    client_close_code = 1009
                                    return
                                await upstream.send(data)
                            await self._state.touch(user_id)
                except WebSocketDisconnect as exc:
                    client_disconnected = True
                    client_close_code = exc.code
                except (ConnectionClosed, OSError):
                    return

            async def _upstream_to_client() -> None:
                nonlocal upstream_close_code
                assert upstream is not None
                try:
                    async for msg in upstream:
                        if isinstance(msg, bytes):
                            if len(msg) > self._max_message_bytes:
                                upstream_close_code = 1009
                                return
                            await websocket.send_bytes(msg)
                        else:
                            if len(msg.encode("utf-8")) > self._max_message_bytes:
                                upstream_close_code = 1009
                                return
                            await websocket.send_text(msg)
                        await self._state.touch(user_id)
                except ConnectionClosed as exc:
                    if exc.rcvd is not None:
                        upstream_close_code = exc.rcvd.code
                    elif exc.sent is not None:
                        upstream_close_code = exc.sent.code
                except (WebSocketDisconnect, RuntimeError, OSError):
                    return

            c2u = asyncio.create_task(_client_to_upstream())
            u2c = asyncio.create_task(_upstream_to_client())
            try:
                # Drain cancelled children with ``asyncio.wait`` rather than
                # ``asyncio.gather(..., return_exceptions=True)``: cancelling a
                # child with ``msg=None`` first causes CPython's ``gather`` to
                # re-raise a bare ``CancelledError()`` when the outer ASGI task
                # is cancelled concurrently, stripping AnyIO's cancel-scope marker
                # (PIT-043).
                await asyncio.wait(
                    {c2u, u2c}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                remaining = [task for task in (c2u, u2c) if not task.done()]
                for task in remaining:
                    task.cancel()
                if remaining:
                    await asyncio.wait(remaining)
                for task in (c2u, u2c):
                    if task.done() and not task.cancelled():
                        task.exception()

            # Release the per-user slot before potentially slow close handshakes.
            _release_once()

            try:
                await upstream.close(code=_safe_close_code(client_close_code))
            except Exception:
                pass
            upstream = None

            if not client_disconnected:
                close_code = _safe_close_code(
                    upstream_close_code
                    if upstream_close_code is not None
                    else client_close_code
                )
                try:
                    await websocket.close(code=close_code)
                except (RuntimeError, WebSocketDisconnect):
                    pass
        finally:
            # First line in finally, zero await before release.
            _release_once()
            if upstream is not None:
                transport = getattr(upstream, "transport", None)
                if transport is not None:
                    transport.abort()
