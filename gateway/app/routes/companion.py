"""Local companion pairing APIs, reverse-WSS bridge endpoint, and internal MCP endpoint.

Strictly decoupled: talks only to ``app.state.companion``, ``app.state.runtime``,
``app.state.auth``, ``app.state.audit``, and ``resolve_identity``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

from app.audit import record_audit
from app.companion import (
    SUPPORTED_PLATFORMS,
    CompanionDeviceRecord,
    CompanionProtocolError,
    CompanionService,
    CompanionSession,
)
from app.companion.bridge import MAX_WS_MESSAGE_BYTES
from app.routes.auth import resolve_identity
from app.routes.common import json_error, read_json_object
from app.runtime.base import RuntimeBackend

router = APIRouter(tags=["companion"])

_NO_STORE = {"cache-control": "no-store"}
_UNAUTHENTICATED = {"detail": "unauthenticated"}
_MAX_PAIR_BODY_BYTES = 4096
_TOUCH_INTERVAL_SECONDS = 30.0
_HELLO_TIMEOUT_SECONDS = 10.0


def _extract_bearer(raw_header: str | None) -> str | None:
    if not raw_header:
        return None
    parts = raw_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _companion_service(request_or_ws: Request | WebSocket) -> CompanionService | None:
    return getattr(request_or_ws.app.state, "companion", None)


@router.get("/api/me/companion/status")
async def companion_status(request: Request) -> JSONResponse:
    identity = await resolve_identity(request)
    if identity is None:
        return JSONResponse(_UNAUTHENTICATED, status_code=401, headers=_NO_STORE)
    companion = _companion_service(request)
    if companion is None:
        return JSONResponse({"detail": "companion unavailable"}, status_code=503, headers=_NO_STORE)
    status = await companion.get_status(identity.user_id)
    return JSONResponse(status, headers=_NO_STORE)


@router.post("/api/me/companion/activation")
async def create_activation(request: Request) -> Response:
    identity = await resolve_identity(request)
    if identity is None:
        return json_error(401, "unauthenticated")
    companion = _companion_service(request)
    if companion is None or not companion.slots:
        return json_error(503, "本部署未启用本地伴侣")
    body = await read_json_object(request, max_bytes=_MAX_PAIR_BODY_BYTES)
    if isinstance(body, Response):
        return body
    mode = body.get("action")
    if mode not in ("start", "pair"):
        return json_error(400, "invalid action")
    session = request.cookies[request.app.state.settings.effective_cookie_name]
    handle, code = companion.activations.create(identity.user_id, session, pair=mode == "pair")
    return JSONResponse(
        {"request": handle, "code": code, "expires_in": companion.activations.ttl},
        headers=_NO_STORE,
    )


@router.post("/api/companion/activate")
async def activate_device(request: Request) -> Response:
    """Native client only. A launch handle alone cannot mint or retrieve a credential."""
    state = request.app.state
    companion = _companion_service(request)
    if companion is None or not companion.slots:
        return json_error(503, "companion unavailable")
    body = await read_json_object(request, max_bytes=_MAX_PAIR_BODY_BYTES)
    if isinstance(body, Response):
        return body
    handle = body.get("request")
    code = body.get("code")
    platform = body.get("platform")
    name = body.get("device_name", "")
    if (not isinstance(handle, str) or not isinstance(name, str)
            or not isinstance(platform, str) or platform not in SUPPORTED_PLATFORMS
            or (code is not None and not isinstance(code, str))):
        return json_error(400, "invalid activation")
    owner = companion.activations.owner(handle)
    identity = await state.auth.get_identity(owner) if owner else None
    # A newer request or revocation may have invalidated this grant during lookup.
    grant = companion.activations.consume(handle, code)
    if grant is None or state.sessions.get_user_id(grant.session) != grant.user_id:
        return json_error(403, "invalid or expired activation")
    if identity is None or identity.user_id != grant.user_id:
        return json_error(403, "session expired")
    if grant.code is None:
        device = await companion.verify_pairing_token(_extract_bearer(request.headers.get("authorization")))
        if device is None or device.user_id != grant.user_id:
            return json_error(403, "pairing required")
        return JSONResponse({"status": "ok"}, headers=_NO_STORE)

    raw_token, device = await _pair_device(request, companion, grant.user_id, platform, name)
    return JSONResponse(
        {"pairing_token": raw_token, "slots": list(companion.slots), "device_id": device.id},
        headers=_NO_STORE,
    )


async def _pair_device(
    request: Request, companion: CompanionService, user_id: str, platform: str, name: str
) -> tuple[str, CompanionDeviceRecord]:
    token, device = await companion.issue_pairing(user_id, platform=platform, device_name=name)
    await record_audit(
        getattr(request.app.state, "audit", None),
        actor=user_id, action="companion.pair", target=user_id, detail=f"platform={device.platform}",
    )
    return token, device


@router.post("/api/me/companion/pair")
async def companion_pair(request: Request) -> JSONResponse:
    identity = await resolve_identity(request)
    if identity is None:
        return JSONResponse(_UNAUTHENTICATED, status_code=401, headers=_NO_STORE)
    companion = _companion_service(request)
    if companion is None:
        return JSONResponse({"detail": "companion unavailable"}, status_code=503, headers=_NO_STORE)
    raw = await request.body()
    if len(raw) > _MAX_PAIR_BODY_BYTES:
        return JSONResponse({"detail": "invalid request"}, status_code=400, headers=_NO_STORE)

    platform = "windows"
    device_name = ""
    if raw.strip():
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return JSONResponse({"detail": "invalid request"}, status_code=400, headers=_NO_STORE)
        if not isinstance(payload, dict):
            return JSONResponse({"detail": "invalid request"}, status_code=400, headers=_NO_STORE)
        if "platform" in payload:
            raw_platform = payload["platform"]
            if not isinstance(raw_platform, str):
                return JSONResponse(
                    {"detail": "companion only supports windows or linux"},
                    status_code=400,
                    headers=_NO_STORE,
                )
            platform = raw_platform
        if "device_name" in payload:
            raw_name = payload["device_name"]
            if not isinstance(raw_name, str):
                return JSONResponse({"detail": "invalid request"}, status_code=400, headers=_NO_STORE)
            device_name = raw_name

    try:
        raw_token, device = await _pair_device(request, companion, identity.user_id, platform, device_name)
    except ValueError:
        return JSONResponse(
            {"detail": "companion only supports windows or linux"},
            status_code=400,
            headers=_NO_STORE,
        )

    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    restart_required = False
    if runtime is not None:
        restart_required = await runtime.get_endpoint(identity.user_id) is not None

    settings = request.app.state.settings
    ws_url = (
        f"{settings.public_origin.replace('https://', 'wss://', 1).replace('http://', 'ws://', 1)}/api/companion/ws"
        if getattr(settings, "public_origin", None)
        else "/api/companion/ws"
    )
    return JSONResponse(
        {
            "pairing_token": raw_token,
            "ws_path": "/api/companion/ws",
            "ws_url": ws_url,
            "restart_required": restart_required,
            "device": {
                "id": device.id,
                "device_name": device.device_name,
                "platform": device.platform,
                "created_at": device.created_at.isoformat(),
            },
        },
        headers=_NO_STORE,
    )


@router.delete("/api/me/companion/pair")
async def companion_revoke(request: Request) -> JSONResponse:
    identity = await resolve_identity(request)
    if identity is None:
        return JSONResponse(_UNAUTHENTICATED, status_code=401, headers=_NO_STORE)
    companion = _companion_service(request)
    if companion is None:
        return JSONResponse({"detail": "companion unavailable"}, status_code=503, headers=_NO_STORE)

    revoked = await companion.revoke_pairing(identity.user_id)
    if revoked:
        await record_audit(
            getattr(request.app.state, "audit", None),
            actor=identity.user_id,
            action="companion.revoke",
            target=identity.user_id,
        )
    return JSONResponse({"revoked": revoked}, headers=_NO_STORE)


@router.websocket("/api/companion/ws")
async def companion_ws(websocket: WebSocket) -> None:
    companion = _companion_service(websocket)
    if companion is None:
        await websocket.send_denial_response(
            JSONResponse({"detail": "companion unavailable"}, status_code=503, headers=_NO_STORE)
        )
        return

    raw_token = _extract_bearer(websocket.headers.get("authorization"))
    device = await companion.verify_pairing_token(raw_token)
    if device is None:
        await websocket.send_denial_response(
            JSONResponse(
                {"detail": "invalid or revoked companion token"},
                status_code=403,
                headers=_NO_STORE,
            )
        )
        return

    auth = getattr(websocket.app.state, "auth", None)
    identity = await auth.get_identity(device.user_id) if auth is not None else None
    if identity is None:
        await websocket.send_denial_response(
            JSONResponse({"detail": "user disabled or unknown"}, status_code=403, headers=_NO_STORE)
        )
        return

    header_platform = websocket.headers.get("x-companion-platform")
    if header_platform is not None and header_platform.strip().lower() not in SUPPORTED_PLATFORMS:
        await websocket.send_denial_response(
            JSONResponse(
                {"detail": "companion only supports windows or linux"},
                status_code=403,
                headers=_NO_STORE,
            )
        )
        return

    await websocket.accept()
    bridge = companion.bridge
    send_lock = asyncio.Lock()
    closed = False
    closed_event = asyncio.Event()

    async def _send_text(text: str) -> None:
        async with send_lock:
            if not closed:
                await websocket.send_text(text)

    async def _close(code: int, reason: str) -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        closed_event.set()
        with contextlib.suppress(Exception):
            await websocket.close(code=code, reason=reason)

    now_mono = time.monotonic()
    session = CompanionSession(
        user_id=device.user_id,
        device_id=device.id,
        platform=device.platform,
        device_name=device.device_name,
        slots=frozenset(),
        send_text=_send_text,
        close=_close,
        connected_at=now_mono,
        last_seen_monotonic=now_mono,
    )

    try:
        raw_hello = await asyncio.wait_for(websocket.receive_text(), timeout=_HELLO_TIMEOUT_SECONDS)
        if len(raw_hello.encode("utf-8")) > MAX_WS_MESSAGE_BYTES:
            await _close(1009, "frame too large")
            return
        hello_obj = json.loads(raw_hello)
        if not isinstance(hello_obj, dict) or hello_obj.get("type") != "hello":
            await _close(4003, "expected hello frame")
            return
        hello_platform = str(hello_obj.get("platform", "")).strip().lower()
        if hello_platform not in SUPPORTED_PLATFORMS:
            await _close(4003, "companion only supports windows or linux")
            return
    except (WebSocketDisconnect, TimeoutError, ValueError):
        await _close(4003, "invalid companion handshake")
        return

    # Rotation can occur while the previous client is still sending its hello.
    async with companion.pairing_lock(device.user_id):
        if await companion.verify_pairing_token(raw_token) is None:
            await _close(4002, "pairing revoked")
            return
        await bridge.register(session)
    heartbeat_task: asyncio.Task[None] | None = None
    last_db_touch = now_mono
    try:
        try:
            await bridge.handle_client_message(session, raw_hello)
        except CompanionProtocolError:
            await _close(4003, "invalid hello frame")
            return

        await companion.touch_device(
            device.id, platform=session.platform, device_name=session.device_name
        )

        async def _heartbeat() -> None:
            interval = bridge.heartbeat_interval_sec
            timeout = bridge.heartbeat_timeout_sec
            while not closed:
                await asyncio.sleep(interval)
                if closed:
                    break
                if time.monotonic() - session.last_seen_monotonic > timeout:
                    await _close(1001, "heartbeat timeout")
                    break
                try:
                    await _send_text(
                        json.dumps({"type": "ping", "ts": int(time.time() * 1000)})
                    )
                except Exception:  # noqa: BLE001
                    await _close(1001, "heartbeat send failed")
                    break

        heartbeat_task = asyncio.create_task(_heartbeat())
        close_wait = asyncio.create_task(closed_event.wait())
        try:
            while not closed:
                recv_task = asyncio.create_task(websocket.receive_text())
                done, _ = await asyncio.wait(
                    {recv_task, close_wait}, return_when=asyncio.FIRST_COMPLETED
                )
                if close_wait in done:
                    recv_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, Exception):
                        await recv_task
                    break
                raw_text = recv_task.result()
                try:
                    await bridge.handle_client_message(session, raw_text)
                except CompanionProtocolError:
                    await _close(1008, "invalid companion protocol frame")
                    break
                if session.panicked:
                    await record_audit(
                        getattr(websocket.app.state, "audit", None),
                        actor=device.user_id,
                        action="companion.panic",
                        target=device.user_id,
                    )
                    await _close(4004, "panic stop")
                    break
                now_mono = time.monotonic()
                if now_mono - last_db_touch >= _TOUCH_INTERVAL_SECONDS:
                    last_db_touch = now_mono
                    await companion.touch_device(device.id)
        except WebSocketDisconnect:
            pass
        finally:
            close_wait.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await close_wait
    finally:
        closed = True
        closed_event.set()
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
        bridge.unregister(device.user_id, session)


async def _verify_internal(
    request: Request, user_id: str, slot: str
) -> tuple[CompanionService | None, Response | None]:
    companion = _companion_service(request)
    if companion is None:
        return None, JSONResponse({"error": "companion unavailable"}, status_code=503, headers=_NO_STORE)
    source_ip = request.client.host if request.client is not None else None
    bearer = _extract_bearer(request.headers.get("authorization"))
    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    ok, status_code, detail = await companion.verify_internal_request(
        user_id,
        source_ip=source_ip,
        bearer_token=bearer,
        runtime=runtime,
    )
    if not ok:
        return None, JSONResponse({"error": detail}, status_code=status_code, headers=_NO_STORE)
    if slot not in companion.allowed_slots(user_id):
        return None, JSONResponse({"error": f"unknown companion slot {slot}"}, status_code=404, headers=_NO_STORE)
    return companion, None


@router.get("/internal/mcp/companion/{user_id}/{slot}")
async def internal_companion_mcp_get(request: Request, user_id: str, slot: str) -> Response:
    _companion, denial = await _verify_internal(request, user_id, slot)
    if denial is not None:
        return denial
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "error": {"code": -32601, "message": "server-initiated streams are not supported"},
        },
        status_code=405,
        headers=_NO_STORE,
    )


@router.delete("/internal/mcp/companion/{user_id}/{slot}")
async def internal_companion_mcp_delete(request: Request, user_id: str, slot: str) -> Response:
    _companion, denial = await _verify_internal(request, user_id, slot)
    if denial is not None:
        return denial
    return Response(status_code=200, headers=_NO_STORE)


@router.post("/internal/mcp/companion/{user_id}/{slot}")
async def internal_companion_mcp_post(request: Request, user_id: str, slot: str) -> Response:
    companion, denial = await _verify_internal(request, user_id, slot)
    if denial is not None:
        return denial
    assert companion is not None

    raw = await request.body()
    if len(raw) > MAX_WS_MESSAGE_BYTES:
        return JSONResponse({"error": "request body too large"}, status_code=413, headers=_NO_STORE)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            status_code=400,
            headers=_NO_STORE,
        )

    is_batch = isinstance(payload, list)
    if not isinstance(payload, (dict, list)) or (is_batch and not payload):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
            status_code=400,
            headers=_NO_STORE,
        )

    messages: list[Any] = payload if is_batch else [payload]
    replies: list[dict[str, Any]] = []
    extra_headers: dict[str, str] = {}
    for item in messages:
        if not isinstance(item, dict):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                },
                status_code=400,
                headers=_NO_STORE,
            )
        reply, headers = await companion.bridge.handle_rpc(user_id, slot, item)
        extra_headers.update(headers)
        if reply is not None:
            replies.append(reply)

    response_headers = {**_NO_STORE, **extra_headers}
    if not replies:
        return Response(status_code=202, headers=response_headers)
    body: Any = replies if is_batch else replies[0]
    return JSONResponse(body, status_code=200, headers=response_headers)
