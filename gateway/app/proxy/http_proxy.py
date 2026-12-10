"""Streaming HTTP and SSE reverse proxy under ``/u/<user>/``.

Contracts enforced here:
- Raw query strings (notably ``plugins/??...``) are forwarded byte-for-byte with
  only ``token=`` parameters stripped; never passed through ``parse_qsl``/``urlencode``.
- Client ``Cookie``, ``Host``, ``Forwarded``, ``X-Real-IP``, ``X-Forwarded-*``,
  ``X-Auth-Request-*``, and hop-by-hop headers are stripped before forwarding.
- Upstream ``dsh-auth-*`` ``Set-Cookie`` headers never reach the browser.
- Upstream ``Location`` redirects are rewritten to stay inside ``/u/<user>/``
  on the browser's host/proto, with any ``token=`` query parameter stripped.
- SSE streams use a bounded 64-chunk queue and 15 s ``: keepalive\\n\\n`` frames.
- Per-user in-flight slots are released synchronously in ``finally`` with zero
  ``await`` before release.
"""

from __future__ import annotations

import asyncio
import logging
from codecs import BOM_UTF8
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from urllib.parse import quote, unquote_plus, urljoin, urlsplit

import httpx
from anyio import CancelScope
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from app.config import Settings
from app.proxy.handshake import HandshakeError, HandshakeManager
from app.runtime.base import BackendError, Endpoint, StateStore

logger = logging.getLogger(__name__)

SSE_QUEUE_MAXSIZE = 64  # [上游锁定值]
SSE_KEEPALIVE_SECONDS = 15.0  # [上游锁定值]
SSE_KEEPALIVE_FRAME = b": keepalive\n\n"
REPLAY_BUFFER_BYTES = 1024 * 1024

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
_STRIP_REQUEST_EXACT = frozenset({"cookie", "host", "content-length", "forwarded", "x-real-ip"})
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_RETRYABLE_POOL_ERRORS = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)
_NO_STORE = {"cache-control": "no-store"}
_EOF = object()


class _PayloadTooLarge(Exception):
    """Internal signal that a streamed request exceeded ``MAX_BODY_MB``."""


class _ClientAborted(Exception):
    """Internal signal that the browser disconnected mid-upload."""


def filter_query_bytes(raw_query: bytes) -> bytes:
    """Strip ``token=`` parameters while preserving all remaining query bytes verbatim."""
    if not raw_query:
        return b""
    kept: list[bytes] = []
    for part in raw_query.split(b"&"):
        raw_name = part.split(b"=", 1)[0].decode("latin-1")
        if unquote_plus(raw_name) == "token":
            continue
        kept.append(part)
    return b"&".join(kept)


def build_upstream_raw_path(scope: Scope, user_id: str, path_param: str) -> bytes:
    """Extract the upstream raw path + filtered query without re-encoding."""
    raw_path: bytes = scope.get("raw_path") or b""
    if b"?" in raw_path:
        raw_path = raw_path.split(b"?", 1)[0]
    raw_query: bytes = scope.get("query_string") or b""
    prefix = f"/u/{user_id}".encode("ascii")
    if raw_path.startswith(prefix + b"/"):
        upstream_path = raw_path[len(prefix) :]
    elif raw_path == prefix:
        upstream_path = b"/"
    else:
        upstream_path = (
            "/" + quote(path_param.lstrip("/"), safe="/:@!$&'()*+,;=-._~")
        ).encode("ascii")
    filtered_qs = filter_query_bytes(raw_query)
    if not filtered_qs:
        return upstream_path
    return upstream_path + b"?" + filtered_qs


def effective_proto(settings: Settings, scope: Scope) -> str:
    """Determine the external browser scheme (``http`` or ``https``)."""
    if settings.public_origin is not None:
        return urlsplit(settings.public_origin).scheme
    if settings.cookie_secure:
        return "https"
    if scope.get("scheme") == "https":
        return "https"
    return "http"


def effective_browser_host(settings: Settings, headers: Headers, endpoint: Endpoint) -> str:
    """Authority the browser used (or configured ``PUBLIC_ORIGIN`` host)."""
    host = headers.get("host", "").strip()
    if host:
        return host
    if settings.public_host:
        return settings.public_host
    return endpoint.authority


def is_dsh_auth_set_cookie(header_value: str) -> bool:
    """True when a ``Set-Cookie`` header belongs to DSH's internal auth cookie."""
    return is_blocked_set_cookie(header_value)


def is_blocked_set_cookie(header_value: str, blocked_names: Iterable[str] = ()) -> bool:
    """True when ``Set-Cookie`` targets DSH auth cookies or a protected portal cookie."""
    first = header_value.split(";", 1)[0]
    name, sep, _value = first.partition("=")
    if not sep:
        return False
    clean = name.strip().lower()
    if clean.startswith("dsh-auth-"):
        return True
    return clean in {item.strip().lower() for item in blocked_names if item}


def _authority_key(authority: str) -> tuple[str, int | None] | None:
    if not authority:
        return None
    try:
        parsed = urlsplit(f"//{authority}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not hostname:
        return None
    return hostname.lower(), port


def rewrite_location(
    location: str,
    *,
    user_id: str,
    browser_host: str,
    dial_authority: str,
    proto: str,
    upstream_target: str = "/",
) -> str:
    """Resolve internal redirects against the upstream request and strip launch tokens."""
    prefix = f"/u/{user_id}"
    prefix_slash = f"/u/{user_id}/"
    try:
        parts = urlsplit(location)
    except ValueError:
        return location
    if parts.scheme not in {"", "http", "https"}:
        return location
    has_authority = bool(parts.netloc)
    if has_authority:
        try:
            loc_host = parts.hostname
            loc_port = parts.port
        except ValueError:
            return location
        if not loc_host:
            return location
        internal_keys = {
            key
            for key in (_authority_key(dial_authority), _authority_key(browser_host))
            if key is not None
        }
        if (loc_host.lower(), loc_port) not in internal_keys:
            return location
    elif parts.scheme:
        parts = urlsplit(
            urljoin(
                f"http://{dial_authority}{upstream_target}",
                parts._replace(scheme="").geturl(),
            )
        )
    else:
        parts = urlsplit(urljoin(f"http://{dial_authority}{upstream_target}", location))

    # Browsers resolve dot segments, including percent-encoded dots. Normalize
    # them on the upstream side before adding the gateway prefix.
    segments: list[str] = []
    path = (parts.path or "/").replace("\\", "/")
    for segment in path[1:].split("/"):
        dot_segment = segment.lower().replace("%2e", ".")
        if dot_segment == "..":
            if segments:
                segments.pop()
        elif dot_segment != ".":
            segments.append(segment)
    if dot_segment in {".", ".."}:
        segments.append("")
    path = "/" + "/".join(segments)
    if path == prefix:
        path = prefix_slash
    elif not path.startswith(prefix_slash):
        path = prefix + path

    query = filter_query_bytes(parts.query.encode("latin-1")).decode("latin-1")
    rewritten = parts._replace(scheme="", netloc="", path=path, query=query).geturl()
    return f"{proto}://{browser_host}{rewritten}" if has_authority else rewritten


def _connection_header_tokens(headers: Iterable[tuple[str, str]]) -> set[str]:
    tokens: set[str] = set()
    for name, value in headers:
        if name.lower() == "connection":
            for item in value.split(","):
                token = item.strip().lower()
                if token:
                    tokens.add(token)
    return tokens


class _GuardedStreamingResponse(StreamingResponse):
    """StreamingResponse that guarantees synchronous slot release before async cleanup."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        status_code: int,
        raw_headers: list[tuple[bytes, bytes]],
        on_release: Callable[[], None],
        on_close: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(content=content, status_code=status_code, media_type=None)
        self.raw_headers = raw_headers
        self._on_release = on_release
        self._on_close = on_close
        self._released = False
        self._closed = False

    def _release_once(self) -> None:
        if not self._released:
            self._released = True
            self._on_release()

    async def _close_once(self) -> None:
        if not self._closed:
            self._closed = True
            await self._on_close()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except ClientDisconnect:
            # Silent close when client drops mid-stream; avoid error tracebacks.
            pass
        finally:
            self._release_once()
            with CancelScope(shield=True):
                await self._close_once()


class HttpProxy:
    """Stateless streaming HTTP and SSE proxy backed by ``HandshakeManager``."""

    def __init__(
        self,
        settings: Settings,
        handshake: HandshakeManager,
        state_store: StateStore,
        client: httpx.AsyncClient,
        *,
        sse_keepalive_seconds: float = SSE_KEEPALIVE_SECONDS,
        sse_queue_maxsize: int = SSE_QUEUE_MAXSIZE,
        replay_buffer_bytes: int = REPLAY_BUFFER_BYTES,
    ) -> None:
        if sse_keepalive_seconds <= 0:
            raise ValueError("sse_keepalive_seconds must be > 0")
        if sse_queue_maxsize < 1:
            raise ValueError("sse_queue_maxsize must be >= 1")
        if replay_buffer_bytes < 0:
            raise ValueError("replay_buffer_bytes must be >= 0")
        self._settings = settings
        self._handshake = handshake
        self._state = state_store
        self._client = client
        self._sse_keepalive_seconds = sse_keepalive_seconds
        self._sse_queue_maxsize = sse_queue_maxsize
        self._replay_buffer_bytes = replay_buffer_bytes

    async def forward(
        self,
        request: Request,
        user_id: str,
        path: str,
        endpoint: Endpoint,
    ) -> Response:
        if not self._state.try_acquire(user_id):
            return JSONResponse(
                {"detail": "too many concurrent requests"},
                status_code=503,
                headers={"retry-after": "2", **_NO_STORE},
            )

        handed_off = False
        upstream_resp: httpx.Response | None = None
        try:
            early = self._check_content_length(request)
            if early is not None:
                return early

            body_or_error = await self._prepare_request_body(request)
            if isinstance(body_or_error, Response):
                return body_or_error
            body, abort_state = body_or_error

            raw_path = build_upstream_raw_path(request.scope, user_id, path)
            upstream_url = httpx.URL(endpoint.base_url, raw_path=raw_path)
            browser_host = effective_browser_host(self._settings, request.headers, endpoint)
            proto = effective_proto(self._settings, request.scope)

            try:
                cookie = await self._handshake.get_cookie(user_id, endpoint, browser_host, proto)
            except HandshakeError:
                return JSONResponse(
                    {"detail": "upstream handshake failed"}, status_code=502, headers=_NO_STORE
                )
            except BackendError:
                return JSONResponse(
                    {"detail": "upstream unavailable"}, status_code=503, headers=_NO_STORE
                )

            upstream_headers = self._build_upstream_headers(
                request,
                browser_host=browser_host,
                proto=proto,
                cookie=cookie,
            )

            upstream_resp, error_resp = await self._send_upstream(
                user_id, request.method, upstream_url, upstream_headers, body, abort_state
            )
            if error_resp is not None:
                return error_resp
            assert upstream_resp is not None

            if upstream_resp.status_code == 401:
                if isinstance(body, bytes):
                    if not self._handshake.is_in_cooldown(
                        user_id, endpoint.authority, browser_host, proto, cookie
                    ):
                        await upstream_resp.aclose()
                        upstream_resp = None
                        try:
                            cookie = await self._handshake.get_cookie(
                                user_id, endpoint, browser_host, proto, stale_cookie=cookie
                            )
                        except HandshakeError:
                            return JSONResponse(
                                {"detail": "upstream handshake failed"},
                                status_code=502,
                                headers=_NO_STORE,
                            )
                        except BackendError:
                            return JSONResponse(
                                {"detail": "upstream unavailable"},
                                status_code=503,
                                headers=_NO_STORE,
                            )
                        retry_headers = [
                            (k, cookie if k == "cookie" else v) for k, v in upstream_headers
                        ]
                        upstream_resp, error_resp = await self._send_upstream(
                            user_id, request.method, upstream_url, retry_headers, body, abort_state
                        )
                        if error_resp is not None:
                            return error_resp
                        assert upstream_resp is not None
                else:
                    self._handshake.invalidate_entry(
                        user_id, endpoint.authority, browser_host, proto
                    )

            await self._state.touch(user_id)

            response_headers, content_encoding = self._filter_response_headers(
                upstream_resp,
                user_id=user_id,
                browser_host=browser_host,
                dial_authority=endpoint.authority,
                proto=proto,
                upstream_target=raw_path.decode("latin-1"),
            )

            content_type = upstream_resp.headers.get("content-type", "").lower()
            has_content_length = "content-length" in upstream_resp.headers
            is_sse = "text/event-stream" in content_type and not has_content_length

            if is_sse:
                response = self._build_sse_response(
                    upstream_resp=upstream_resp,
                    user_id=user_id,
                    response_headers=response_headers,
                    content_encoding=content_encoding,
                )
                self._state.convert_to_stream(user_id)
            else:
                response = self._build_standard_response(
                    method=request.method,
                    upstream_resp=upstream_resp,
                    user_id=user_id,
                    response_headers=response_headers,
                )

            handed_off = True
            return response
        finally:
            if not handed_off:
                self._state.release(user_id)
                if upstream_resp is not None:
                    with CancelScope(shield=True):
                        try:
                            await upstream_resp.aclose()
                        except Exception:
                            pass

    def _check_content_length(self, request: Request) -> Response | None:
        raw_cl = request.headers.get("content-length")
        if raw_cl is None:
            return None
        try:
            length = int(raw_cl.strip())
        except ValueError:
            return JSONResponse({"detail": "invalid content-length"}, status_code=400)
        if length < 0:
            return JSONResponse({"detail": "invalid content-length"}, status_code=400)
        if length > self._settings.max_body_bytes:
            return JSONResponse({"detail": "payload too large"}, status_code=413)
        return None

    async def _prepare_request_body(
        self, request: Request
    ) -> tuple[bytes | AsyncIterator[bytes], list[str]] | Response:
        max_bytes = self._settings.max_body_bytes
        abort_state: list[str] = []
        stream = request.stream()
        buf = bytearray()

        try:
            while True:
                try:
                    chunk = await anext(stream)
                except StopAsyncIteration:
                    return bytes(buf), abort_state
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    return JSONResponse({"detail": "payload too large"}, status_code=413)
                buf.extend(chunk)
                if len(buf) > self._replay_buffer_bytes:
                    break
        except ClientDisconnect:
            return Response(status_code=499)

        initial = bytes(buf)
        total = len(initial)

        async def _remaining_stream() -> AsyncIterator[bytes]:
            nonlocal total
            yield initial
            try:
                async for chunk in stream:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        abort_state.append("too_large")
                        raise _PayloadTooLarge()
                    yield chunk
            except ClientDisconnect:
                abort_state.append("client_aborted")
                raise _ClientAborted() from None

        return _remaining_stream(), abort_state

    def _build_upstream_headers(
        self,
        request: Request,
        *,
        browser_host: str,
        proto: str,
        cookie: str,
    ) -> list[tuple[str, str]]:
        raw_items = request.headers.items()
        conn_tokens = _connection_header_tokens(raw_items)
        skip = _HOP_BY_HOP | _STRIP_REQUEST_EXACT | conn_tokens
        wants_sse = "text/event-stream" in request.headers.get("accept", "").lower()

        out: list[tuple[str, str]] = []
        for raw_key, raw_val in request.scope.get("headers", []):
            key_lower = raw_key.decode("latin-1").lower()
            if (
                key_lower in skip
                or key_lower.startswith("x-forwarded-")
                or key_lower.startswith("x-auth-request-")
            ):
                continue
            if wants_sse and key_lower == "accept-encoding":
                continue
            out.append((key_lower, raw_val.decode("latin-1")))

        if wants_sse:
            out.append(("accept-encoding", "identity"))
        out.append(("host", browser_host))
        out.append(("x-forwarded-host", browser_host))
        out.append(("x-forwarded-proto", proto))
        out.append(("cookie", cookie))
        return out

    async def _send_upstream(
        self,
        user_id: str,
        method: str,
        url: httpx.URL,
        headers: list[tuple[str, str]],
        body: bytes | AsyncIterator[bytes],
        abort_state: list[str],
    ) -> tuple[httpx.Response | None, Response | None]:
        content: bytes | AsyncIterator[bytes] | None = body if body != b"" else None
        can_retry = method.upper() in _IDEMPOTENT_METHODS and isinstance(body, bytes)
        for attempt in range(2):
            req = self._client.build_request(method, url, headers=headers, content=content)
            try:
                resp = await self._client.send(req, stream=True)
                return resp, None
            except _PayloadTooLarge:
                return None, JSONResponse({"detail": "payload too large"}, status_code=413)
            except _ClientAborted:
                return None, Response(status_code=499)
            except httpx.HTTPError as exc:
                if abort_state:
                    reason = abort_state[-1]
                    if reason == "too_large":
                        return None, JSONResponse({"detail": "payload too large"}, status_code=413)
                    if reason == "client_aborted":
                        return None, Response(status_code=499)
                if attempt == 0 and can_retry and isinstance(exc, _RETRYABLE_POOL_ERRORS):
                    continue
                self._handshake.invalidate_runtime_ready(user_id)
                logger.warning(
                    "upstream HTTP error user=%s method=%s exc=%s",
                    user_id,
                    method,
                    type(exc).__name__,
                )
                return None, JSONResponse(
                    {"detail": "upstream unavailable"}, status_code=502, headers=_NO_STORE
                )
        raise AssertionError("unreachable")

    def _filter_response_headers(
        self,
        upstream_resp: httpx.Response,
        *,
        user_id: str,
        browser_host: str,
        dial_authority: str,
        proto: str,
        upstream_target: str,
    ) -> tuple[list[tuple[bytes, bytes]], str]:
        items = upstream_resp.headers.multi_items()
        conn_tokens = _connection_header_tokens(items)
        skip = _HOP_BY_HOP | conn_tokens

        blocked_cookies = (
            self._settings.effective_cookie_name,
            self._settings.cookie_name,
            self._settings.host_cookie_name,
        )
        filtered: list[tuple[bytes, bytes]] = []
        content_encoding = ""
        for name, value in items:
            lower = name.lower()
            if lower in skip:
                continue
            if lower == "set-cookie" and is_blocked_set_cookie(value, blocked_cookies):
                continue
            if lower == "content-encoding":
                content_encoding = value.strip().lower()
            if lower == "location":
                value = rewrite_location(
                    value,
                    user_id=user_id,
                    browser_host=browser_host,
                    dial_authority=dial_authority,
                    proto=proto,
                    upstream_target=upstream_target,
                )
            filtered.append((lower.encode("latin-1"), value.encode("latin-1")))
        return filtered, content_encoding

    def _build_sse_response(
        self,
        *,
        upstream_resp: httpx.Response,
        user_id: str,
        response_headers: list[tuple[bytes, bytes]],
        content_encoding: str,
    ) -> _GuardedStreamingResponse:
        compressed = content_encoding not in {"", "identity"}
        headers = [
            (k, v)
            for k, v in response_headers
            if k != b"x-accel-buffering" and (not compressed or k != b"content-encoding")
        ]
        headers.append((b"x-accel-buffering", b"no"))

        queue: asyncio.Queue[bytes | Exception | object] = asyncio.Queue(
            maxsize=self._sse_queue_maxsize
        )
        source_iter = upstream_resp.aiter_bytes() if compressed else upstream_resp.aiter_raw()

        async def _pump() -> None:
            try:
                async for chunk in source_iter:
                    if chunk:
                        await queue.put(chunk)
            except Exception as exc:
                await queue.put(exc)
            else:
                await queue.put(_EOF)

        reader_task = asyncio.create_task(_pump())

        async def _sse_stream() -> AsyncIterator[bytes]:
            tail = b""
            bom_prefix = b""
            at_start = True
            while True:
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=self._sse_keepalive_seconds
                    )
                except TimeoutError:
                    # A heartbeat contains a blank line, which dispatches any
                    # pending event. Wait for a complete event boundary first.
                    last_line = tail[:-2] if tail.endswith(b"\r\n") else tail[:-1]
                    if not tail or (
                        tail.endswith((b"\r", b"\n")) and last_line.endswith((b"\r", b"\n"))
                    ):
                        if tail.endswith(b"\r"):
                            # Complete a trailing CRLF before adding the comment.
                            tail = (tail + b"\n")[-4:]
                            yield b"\n" + SSE_KEEPALIVE_FRAME
                        else:
                            yield SSE_KEEPALIVE_FRAME
                    continue
                if item is _EOF:
                    if bom_prefix:
                        yield bom_prefix
                    break
                if isinstance(item, httpx.HTTPError):
                    raise RuntimeError("upstream SSE stream interrupted") from None
                if isinstance(item, Exception):
                    raise item
                assert isinstance(item, bytes)
                if at_start:
                    item = bom_prefix + item
                    if len(item) < len(BOM_UTF8) and BOM_UTF8.startswith(item):
                        bom_prefix = item
                        continue
                    # A heartbeat may already be on the wire. Strip only the
                    # leading UTF-8 BOM, which an SSE parser would ignore.
                    item = item.removeprefix(BOM_UTF8)
                    bom_prefix = b""
                    at_start = False
                    if not item:
                        continue
                await self._state.touch(user_id)
                tail = (tail + item[-4:])[-4:]
                yield item

        async def _close_sse() -> None:
            if not reader_task.done():
                reader_task.cancel()
                await asyncio.wait((reader_task,))
            if not reader_task.cancelled():
                reader_task.exception()
            await upstream_resp.aclose()

        return _GuardedStreamingResponse(
            _sse_stream(),
            status_code=upstream_resp.status_code,
            raw_headers=headers,
            on_release=lambda: self._state.release_stream(user_id),
            on_close=_close_sse,
        )

    def _build_standard_response(
        self,
        *,
        method: str,
        upstream_resp: httpx.Response,
        user_id: str,
        response_headers: list[tuple[bytes, bytes]],
    ) -> _GuardedStreamingResponse:
        no_body = method.upper() == "HEAD" or upstream_resp.status_code in {204, 304}

        async def _body_stream() -> AsyncIterator[bytes]:
            if no_body:
                return
            try:
                async for chunk in upstream_resp.aiter_raw():
                    if chunk:
                        await self._state.touch(user_id)
                        yield chunk
            except httpx.HTTPError:
                # Headers were already sent. Abort the body so downstream
                # clients can detect the interrupted transfer.
                raise RuntimeError("upstream HTTP stream interrupted") from None

        return _GuardedStreamingResponse(
            _body_stream(),
            status_code=upstream_resp.status_code,
            raw_headers=response_headers,
            on_release=lambda: self._state.release(user_id),
            on_close=upstream_resp.aclose,
        )
