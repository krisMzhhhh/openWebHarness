"""Layer-5 acceptance: high-fidelity prefix proxy (/u/<user>/), handshake, SSE, WS."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient
from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient, WebSocketDenialResponse
from websockets.asyncio.server import ServerConnection, serve as ws_serve

from app.auth.base import AuthProvider, UserIdentity
from app.config import Settings
from app.db.database import create_database
from app.main import create_app
from app.llm_proxy import LLM_TOKEN_ENV
from app.presets.schemas import (
    PATCH_MOUNT,
    SKILLS_MOUNT,
    ContainerLaunchSpec,
    MountSpec,
)
from app.proxy import (
    SSE_KEEPALIVE_FRAME,
    SSE_KEEPALIVE_SECONDS,
    SSE_QUEUE_MAXSIZE,
    WS_MAX_MESSAGE_BYTES,
    WsProxy,
    filter_query_bytes,
    rewrite_location,
)
from app.runtime.base import (
    CapacityError,
    ContainerExitedError,
    Endpoint,
    InMemoryStateStore,
    LaunchTimeoutError,
    ManagedContainer,
    RuntimeBackend,
)

ORIGIN = {"origin": "http://testserver"}


class FakeAuth(AuthProvider):
    def __init__(self) -> None:
        self.users = {
            "alice": UserIdentity("alice", "alice", "default", False),
            "bob": UserIdentity("bob", "bob", "default", False),
            "admin": UserIdentity("admin", "admin", "default", True),
        }

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        if password == "secret" and username in self.users:
            return self.users[username]
        return None

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        return self.users.get(user_id)


class FakeInjector:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.threads: list[int] = []

    def render(self, role: str) -> ContainerLaunchSpec:
        self.calls.append(role)
        self.threads.append(threading.get_ident())
        return ContainerLaunchSpec(
            image="openharness-dsh:test",
            env={"DSH_BUNDLED_SKILL_DIR": "/etc/openharness/skills"},
            mounts=[
                MountSpec(source="/tmp/skills", target=SKILLS_MOUNT, read_only=True),
                MountSpec(source="/tmp/cordis.patch.yml", target=PATCH_MOUNT, read_only=True),
            ],
            patch_yaml="[]\n",
            patch_path="/tmp/cordis.patch.yml",
            llm_api_key_env="OPENAI_API_KEY",
            llm_proxy_token_env=LLM_TOKEN_ENV,
        )


class FakeRuntime(RuntimeBackend):
    def __init__(self, endpoint: Endpoint | None = None) -> None:
        self.endpoint = endpoint
        self.running: dict[str, Endpoint] = {}
        self.wait_for_ready: asyncio.Event | None = None
        self.logs: dict[str, str] = {}
        self.ensure_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.read_log_calls: list[str] = []
        self.invalidate_ready_calls: list[str] = []
        self.raise_on_ensure: Exception | None = None

    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        self.ensure_calls.append(user_id)
        if self.raise_on_ensure is not None:
            raise self.raise_on_ensure
        if self.wait_for_ready is not None:
            await self.wait_for_ready.wait()
        if user_id not in self.running and self.endpoint is not None:
            self.running[user_id] = self.endpoint
        return self.running[user_id]

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        return self.running.get(user_id)

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        if self.wait_for_ready is not None and not self.wait_for_ready.is_set():
            return None
        return await self.get_endpoint(user_id)

    async def read_tail_logs(self, user_id: str, lines: int = 2000) -> str:
        self.read_log_calls.append(user_id)
        return self.logs.get(user_id, "")

    async def stop(self, user_id: str) -> None:
        self.stop_calls.append(user_id)
        self.running.pop(user_id, None)

    async def remove(self, user_id: str) -> None:
        self.running.pop(user_id, None)

    async def list_managed(self) -> list[ManagedContainer]:
        return []

    async def ping(self) -> None:
        return None

    def invalidate_ready(self, user_id: str) -> None:
        self.invalidate_ready_calls.append(user_id)


@dataclass
class RecordedHttpRequest:
    method: str
    raw_target: str
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        target = name.lower()
        for k, v in self.headers:
            if k.lower() == target:
                return v
        return None


@dataclass
class RecordedWsRequest:
    path: str
    headers: dict[str, str]
    subprotocol: str | None


@dataclass
class UpstreamHarness:
    """Loopback raw HTTP/SSE + WebSocket upstream server on a dedicated thread loop."""

    loop: asyncio.AbstractEventLoop
    thread: threading.Thread
    http_port: int
    ws_port: int
    http_requests: list[RecordedHttpRequest] = field(default_factory=list)
    handshake_requests: list[RecordedHttpRequest] = field(default_factory=list)
    ws_requests: list[RecordedWsRequest] = field(default_factory=list)
    ws_closed_events: list[threading.Event] = field(default_factory=list)
    http_handler: Callable[[RecordedHttpRequest, asyncio.StreamWriter], Any] | None = None
    ws_handler: Callable[[ServerConnection], Any] | None = None
    _stop_event: asyncio.Event | None = None

    def close(self) -> None:
        if self._stop_event is not None:
            self.loop.call_soon_threadsafe(self._stop_event.set)
        self.thread.join(timeout=5)


def _start_upstream_harness() -> UpstreamHarness:
    ready = threading.Event()
    holder: dict[str, UpstreamHarness] = {}

    async def _run() -> None:
        stop_event = asyncio.Event()
        harness = UpstreamHarness(
            loop=asyncio.get_running_loop(),
            thread=threading.current_thread(),
            http_port=0,
            ws_port=0,
            _stop_event=stop_event,
        )

        async def _handle_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                while True:
                    head = await reader.readuntil(b"\r\n\r\n")
                    lines = head[:-4].decode("latin-1").split("\r\n")
                    method, raw_target, _proto = lines[0].split(" ", 2)
                    headers: list[tuple[str, str]] = []
                    content_length = 0
                    chunked = False
                    for line in lines[1:]:
                        name, _sep, value = line.partition(":")
                        val = value.strip()
                        headers.append((name.strip(), val))
                        if name.strip().lower() == "content-length":
                            content_length = int(val)
                        elif name.strip().lower() == "transfer-encoding" and "chunked" in val.lower():
                            chunked = True

                    if chunked:
                        buf = bytearray()
                        while True:
                            size_line = await reader.readuntil(b"\r\n")
                            size = int(size_line[:-2].split(b";", 1)[0], 16)
                            if size == 0:
                                await reader.readuntil(b"\r\n")
                                break
                            buf.extend(await reader.readexactly(size))
                            await reader.readexactly(2)
                        body = bytes(buf)
                    elif content_length > 0:
                        body = await reader.readexactly(content_length)
                    else:
                        body = b""

                    rec = RecordedHttpRequest(method, raw_target, headers, body)
                    if raw_target.startswith("/?token="):
                        harness.handshake_requests.append(rec)
                    else:
                        harness.http_requests.append(rec)

                    assert harness.http_handler is not None
                    res = harness.http_handler(rec, writer)
                    if asyncio.iscoroutine(res):
                        res = await res
                    await writer.drain()
                    if res is False or writer.is_closing() or any(
                        k.lower() == "connection" and v.lower() == "close" for k, v in headers
                    ):
                        break
            except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
                pass
            finally:
                try:
                    writer.close()
                except Exception:
                    pass

        async def _process_ws_request(connection: ServerConnection, request: Any) -> Any:
            hdrs = {k.lower(): v for k, v in request.headers.raw_items()}
            harness.ws_requests.append(
                RecordedWsRequest(
                    path=request.path,
                    headers=hdrs,
                    subprotocol=hdrs.get("sec-websocket-protocol"),
                )
            )
            if request.path.startswith("/?token="):
                # Handshake endpoint hit on the WS port!
                rec = RecordedHttpRequest(
                    "GET",
                    request.path,
                    [(k, v) for k, v in request.headers.raw_items()],
                    b"",
                )
                harness.handshake_requests.append(rec)
                from websockets.datastructures import Headers
                from websockets.http11 import Response as WsResponse

                host = hdrs.get("host", "")
                token = request.path.split("token=", 1)[1]
                return WsResponse(
                    303,
                    "See Other",
                    Headers(
                        [
                            ("Location", "/"),
                            (
                                "Set-Cookie",
                                f"dsh-auth-ws=ws-cookie-{token}-{host}; Path=/; HttpOnly",
                            ),
                        ]
                    ),
                    b"",
                )
            if hdrs.get("cookie") == "dsh-auth-ws=stale":
                from websockets.datastructures import Headers
                from websockets.http11 import Response as WsResponse

                return WsResponse(401, "Unauthorized", Headers([]), b"unauthorized")
            return None

        async def _handle_ws(websocket: ServerConnection) -> None:
            closed_ev = threading.Event()
            harness.ws_closed_events.append(closed_ev)
            try:
                assert harness.ws_handler is not None
                res = harness.ws_handler(websocket)
                if asyncio.iscoroutine(res):
                    await res
            finally:
                closed_ev.set()

        http_srv = await asyncio.start_server(_handle_http, "127.0.0.1", 0)
        ws_srv = await ws_serve(
            _handle_ws,
            "127.0.0.1",
            0,
            process_request=_process_ws_request,
            max_size=32 * 1024 * 1024,
        )
        harness.http_port = http_srv.sockets[0].getsockname()[1]
        harness.ws_port = ws_srv.sockets[0].getsockname()[1]
        holder["h"] = harness
        ready.set()
        await stop_event.wait()
        ws_srv.close()
        await ws_srv.wait_closed()
        http_srv.close()
        await http_srv.wait_closed()

    def _thread_main() -> None:
        asyncio.run(_run())

    thread = threading.Thread(target=_thread_main, daemon=True)
    thread.start()
    assert ready.wait(timeout=5)
    return holder["h"]


@pytest.fixture
def upstream() -> UpstreamHarness:
    h = _start_upstream_harness()
    yield h
    h.close()


def _write_http_response(
    writer: asyncio.StreamWriter,
    status: int,
    reason: str,
    headers: list[tuple[str, str]],
    body: bytes,
) -> None:
    lines = [f"HTTP/1.1 {status} {reason}"]
    has_cl = any(k.lower() == "content-length" for k, _ in headers)
    if not has_cl and status not in {204, 304}:
        lines.append(f"Content-Length: {len(body)}")
    for k, v in headers:
        lines.append(f"{k}: {v}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data: dict[str, object] = {
        "data_dir": tmp_path / "data",
        "allow_insecure_cookies": True,
        "_env_file": None,
    }
    data.update(overrides)
    return Settings(**data)


async def _login(
    client: AsyncClient, username: str = "alice", origin: str | None = None
) -> None:
    hdrs = {"origin": origin} if origin is not None else ORIGIN
    resp = await client.post(
        "/login",
        json={"id_number": username, "password": "secret"},
        headers=hdrs,
    )
    assert resp.status_code == 200


# --- pure helpers -------------------------------------------------------------


def test_filter_query_bytes_preserves_double_question_mark_and_strips_token() -> None:
    raw = b"?@deepseek-ai/dsh-client-modules/client.js&token=secret123&v=1%2B2"
    assert (
        filter_query_bytes(raw)
        == b"?@deepseek-ai/dsh-client-modules/client.js&v=1%2B2"
    )
    assert filter_query_bytes(b"token=only") == b""
    assert filter_query_bytes(b"a=1&token=x&b=2") == b"a=1&b=2"


def test_rewrite_location_covers_relative_absolute_external_and_token_strip() -> None:
    kw = {
        "user_id": "alice",
        "browser_host": "portal.local",
        "dial_authority": "127.0.0.1:41234",
        "proto": "https",
    }
    assert rewrite_location("/login", **kw) == "/u/alice/login"
    assert rewrite_location("/", **kw) == "/u/alice/"
    assert rewrite_location("/u/alice/chat", **kw) == "/u/alice/chat"
    assert rewrite_location("/u/alice", **kw) == "/u/alice/"
    assert (
        rewrite_location("http://127.0.0.1:41234/sub?a=1&token=leak#sec", **kw)
        == "https://portal.local/u/alice/sub?a=1#sec"
    )
    assert (
        rewrite_location("http://portal.local/sub?x=1", **kw)
        == "https://portal.local/u/alice/sub?x=1"
    )
    assert (
        rewrite_location("https://external.example/doc?token=keep", **kw)
        == "https://external.example/doc?token=keep"
    )
    assert rewrite_location("rel/path", **kw) == "/u/alice/rel/path"
    assert (
        rewrite_location("./chat?token=hidden&v=%2B", upstream_target="/work/start", **kw)
        == "/u/alice/work/chat?v=%2B"
    )
    assert rewrite_location("../../chat", upstream_target="/work/start", **kw) == "/u/alice/chat"
    assert rewrite_location("/%2e%2e/chat", **kw) == "/u/alice/chat"
    assert (
        rewrite_location("//127.0.0.1:41234/chat?token=hidden", **kw)
        == "https://portal.local/u/alice/chat"
    )
    assert rewrite_location("//external.example/x", **kw) == "//external.example/x"


# --- HTTP proxy contracts -----------------------------------------------------


@pytest.mark.asyncio
async def test_raw_double_question_query_headers_cookies_and_location_rewrite(
    tmp_path: Path, upstream: UpstreamHarness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore.http11")
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = f"dsh web: http://127.0.0.1:{upstream.http_port}/?token=tok1\n"

    def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> None:
        if req.raw_target.startswith("/?token="):
            _write_http_response(
                writer,
                303,
                "See Other",
                [
                    ("Location", "/"),
                    ("Set-Cookie", "dsh-auth-sid=cookie-val-1; Path=/; HttpOnly"),
                ],
                b"",
            )
            return
        if req.raw_target.startswith("/redirect-test"):
            _write_http_response(
                writer,
                302,
                "Found",
                [
                    ("Location", f"http://127.0.0.1:{upstream.http_port}/chat?token=leak&ok=1"),
                    ("Set-Cookie", "dsh-auth-sid=leak; Path=/"),
                    ("Set-Cookie", "ui-theme=dark; Path=/"),
                ],
                b"",
            )
            return
        _write_http_response(
            writer,
            200,
            "OK",
            [("Content-Type", "application/javascript")],
            b"console.log('ok');",
        )

    upstream.http_handler = handler

    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    store = InMemoryStateStore()
    app = create_app(
        _settings(tmp_path, public_origin="https://portal.local"),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://portal.local"
            ) as client:
                await _login(client, "alice", origin="http://portal.local")

                r = await client.get(
                    "/u/alice/plugins/??@deepseek-ai/dsh-client-modules/client.js&token=evil&v=1",
                    headers={
                        "X-Forwarded-For": "1.2.3.4",
                        "X-Forwarded-Host": "attacker.local",
                        "X-Forwarded-Proto": "http",
                        "X-Auth-Request-User": "root",
                        "Forwarded": "for=1.2.3.4",
                    },
                )
                assert r.status_code == 200
                assert r.text == "console.log('ok');"
                assert store.in_flight("alice") == 0
                assert "tok1" not in caplog.text
                assert "cookie-val-1" not in caplog.text
                assert any(
                    record.name == "httpx" and "/plugins/??" in record.getMessage()
                    for record in caplog.records
                )

                assert len(upstream.handshake_requests) == 1
                hs = upstream.handshake_requests[0]
                assert hs.header("host") == "portal.local"
                assert hs.header("x-forwarded-proto") == "https"

                assert len(upstream.http_requests) == 1
                up = upstream.http_requests[0]
                assert (
                    up.raw_target
                    == "/plugins/??@deepseek-ai/dsh-client-modules/client.js&v=1"
                )
                assert up.header("cookie") == "dsh-auth-sid=cookie-val-1"
                assert up.header("host") == "portal.local"
                assert up.header("x-forwarded-proto") == "https"
                assert up.header("x-forwarded-host") == "portal.local"
                assert up.header("x-forwarded-for") is None
                assert up.header("x-auth-request-user") is None
                assert up.header("forwarded") is None

                # Redirect rewrites Location and strips dsh-auth-* while keeping non-auth cookies.
                r2 = await client.get("/u/alice/redirect-test", follow_redirects=False)
                assert r2.status_code == 302
                assert r2.headers["location"] == "https://portal.local/u/alice/chat?ok=1"
                set_cookies = r2.headers.get_list("set-cookie")
                assert all("dsh-auth-" not in sc.lower() for sc in set_cookies)
                assert any("ui-theme=dark" in sc for sc in set_cookies)
                assert len(upstream.handshake_requests) == 1  # cookie cached!
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_prefix_redirect_ownership_and_unauth_responses(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.running["admin"] = endpoint

    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        preset_injector=FakeInjector(),
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                # Unauthenticated HTML vs API
                unauth_html = await client.get(
                    "/u/alice/", headers={"accept": "text/html"}, follow_redirects=False
                )
                assert unauth_html.status_code == 303
                assert unauth_html.headers["location"] == "/login"

                unauth_api = await client.get("/u/alice/api/me", follow_redirects=False)
                assert unauth_api.status_code == 401

                await _login(client, "alice")

                # 308 trailing slash normalization strips token= and preserves ??
                slash = await client.get(
                    "/u/alice?a=1&token=leak", follow_redirects=False
                )
                assert slash.status_code == 308
                assert slash.headers["location"] == "/u/alice/?a=1"

                # Invalid user_id -> 404
                assert (await client.get("/u/Bad_User/")).status_code == 404

                # Cross-user access -> 403
                assert (await client.get("/u/bob/")).status_code == 403
                assert (await client.get("/u/bob")).status_code == 403

                # Even admin cannot open another user's /u/<user>/ prefix
                await _login(client, "admin")
                assert (await client.get("/u/alice/")).status_code == 403
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_handshake_coalescing_and_401_single_rehandshake(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/token?token=tok1\n"
    state = {"valid_cookie": "dsh-auth-sid=v1", "auth_calls": 0}

    def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> None:
        if req.raw_target.startswith("/?token="):
            tok = req.raw_target.split("token=", 1)[1]
            cookie_val = "v1" if tok == "tok1" else "v2"
            _write_http_response(
                writer,
                303,
                "See Other",
                [("Set-Cookie", f"dsh-auth-sid={cookie_val}; Path=/")],
                b"",
            )
            return
        state["auth_calls"] += 1
        if req.header("cookie") != state["valid_cookie"]:
            _write_http_response(writer, 401, "Unauthorized", [], b"stale")
            return
        _write_http_response(writer, 200, "OK", [], b"fresh:" + req.body)

    upstream.http_handler = handler

    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    store = InMemoryStateStore()
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await _login(client, "alice")

                # Concurrent cold requests coalesce into one handshake.
                resps = await asyncio.gather(
                    *(client.get(f"/u/alice/item/{i}") for i in range(5))
                )
                assert [r.status_code for r in resps] == [200] * 5
                assert len(upstream.handshake_requests) == 1

                # Container restarted with new token; old cookie now triggers 401 -> 1 refresh.
                runtime.logs["alice"] += "dsh web: http://127.0.0.1/token?token=tok2\n"
                state["valid_cookie"] = "dsh-auth-sid=v2"
                r = await client.post(
                    "/u/alice/api/echo", content=b"payload", headers=ORIGIN
                )
                assert r.status_code == 200
                assert r.content == b"fresh:payload"
                assert len(upstream.handshake_requests) == 2

                # Persistent 401 does not infinite-loop: retries once and returns 401.
                state["valid_cookie"] = "dsh-auth-sid=never"
                before = len(upstream.handshake_requests)
                r_fail = await client.get("/u/alice/still-401")
                assert r_fail.status_code == 401
                assert len(upstream.handshake_requests) == before + 1
                assert store.in_flight("alice") == 0
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_sse_keepalive_and_slot_release_on_completion_and_cancel(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=sse1\n"

    observed_in_flight: list[int] = []
    upstream_closed = threading.Event()
    store = InMemoryStateStore()

    async def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> bool:
        if req.raw_target.startswith("/?token="):
            _write_http_response(
                writer,
                303,
                "See Other",
                [("Set-Cookie", "dsh-auth-sid=sse; Path=/")],
                b"",
            )
            return True
        observed_in_flight.append(store.in_flight("alice"))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n\r\n"
        )
        await writer.drain()
        if req.raw_target == "/events-cancel":
            # Leave the upstream open past the client's disconnect deadline and
            # detect when the gateway closes the upstream socket.
            try:
                for _ in range(100):
                    await asyncio.sleep(0.06)
                    writer.write(b": upstream-ping\n\n")
                    await writer.drain()
                    if writer.is_closing():
                        break
            except (ConnectionError, OSError):
                pass
            finally:
                upstream_closed.set()
            return False
        await asyncio.sleep(0.12)
        writer.write(b"\xef")
        await writer.drain()
        await asyncio.sleep(0.06)
        writer.write(b"\xbb\xbfdata: hel")
        await writer.drain()
        await asyncio.sleep(0.12)
        writer.write(b"lo\r\n\r")
        await writer.drain()
        await asyncio.sleep(0.12)
        writer.write(b"\ndata: after\n\n")
        await writer.drain()
        writer.close()
        return False

    upstream.http_handler = handler

    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
        sse_keepalive_seconds=0.04,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=5)
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(2):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with AsyncClient(base_url=origin, trust_env=False) as client:
                await _login(client, "alice", origin=origin)
                async with client.stream("GET", "/u/alice/events") as resp:
                    assert resp.status_code == 200
                    assert resp.headers.get("x-accel-buffering") == "no"
                    chunks = [chunk async for chunk in resp.aiter_bytes()]
                combined = b"".join(chunks)
                assert observed_in_flight == [1]
                assert SSE_KEEPALIVE_FRAME in combined
                hello_idx = combined.index(b"data: hello\r\n\r\n")
                after_idx = combined.index(b"data: after\n\n")
                assert hello_idx < after_idx
                assert SSE_KEEPALIVE_FRAME in combined[:hello_idx]
                assert (
                    SSE_KEEPALIVE_FRAME
                    in combined[hello_idx + len(b"data: hello\r\n\r\n") : after_idx]
                )
                assert store.in_flight("alice") == 0

                # Close the real downstream socket while the upstream is still open.
                async with client.stream("GET", "/u/alice/events-cancel") as resp2:
                    assert resp2.status_code == 200
                    assert await anext(resp2.aiter_bytes()) == SSE_KEEPALIVE_FRAME
                    assert store.in_flight("alice") == 1
                    assert store.open_streams("alice") == 1
                    assert store.active_requests("alice") == 0
                async with asyncio.timeout(2):
                    while store.in_flight("alice") or not upstream_closed.is_set():
                        await asyncio.sleep(0.01)
                assert store.open_streams("alice") == 0
                assert store.active_requests("alice") == 0
        finally:
            server.should_exit = True
            await serving
            await db.dispose()


@pytest.mark.parametrize("content_type", ["application/json", "text/event-stream"])
async def test_truncated_upstream_is_reported_as_a_failed_transfer(
    tmp_path: Path, upstream: UpstreamHarness, content_type: str
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=test\n"
    store = InMemoryStateStore()

    def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> bool:
        if req.raw_target.startswith("/?token="):
            _write_http_response(writer, 303, "See Other", [("Set-Cookie", "dsh-auth-test=1")], b"")
            return True
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\n"
            "Transfer-Encoding: chunked\r\n\r\n".encode("ascii") + b"4\r\ndata\r\n"
        )
        return False  # EOF before the terminal chunk

    upstream.http_handler = handler
    app = create_app(_settings(tmp_path), auth=FakeAuth(), runtime=runtime, state_store=store)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            await _login(client)
            with pytest.raises(RuntimeError, match="upstream (HTTP|SSE) stream interrupted"):
                await client.get("/u/alice/incomplete")
            assert store.in_flight("alice") == 0


@pytest.mark.asyncio
async def test_body_limit_413_concurrency_503_and_client_disconnect_499(
    tmp_path: Path, upstream: UpstreamHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=t1\n"

    def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> None:
        if req.raw_target.startswith("/?token="):
            _write_http_response(
                writer, 303, "See Other", [("Set-Cookie", "dsh-auth-sid=c1; Path=/")], b""
            )
            return
        _write_http_response(writer, 200, "OK", [], b"ok")

    upstream.http_handler = handler

    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    store = InMemoryStateStore(in_flight_limit=1)
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await _login(client, "alice")

                # 1. Early Content-Length > 300 MiB -> 413
                big = await client.post(
                    "/u/alice/upload",
                    headers={**ORIGIN, "content-length": str(300 * 1024 * 1024 + 1)},
                )
                assert big.status_code == 413
                assert store.in_flight("alice") == 0

                # 2. Streaming chunked overflow beyond limit -> 413
                monkeypatch.setattr(Settings, "max_body_bytes", property(lambda self: 1024))
                app.state.http_proxy._replay_buffer_bytes = 256

                async def _chunks():
                    yield b"a" * 600
                    yield b"b" * 600

                chunked_big = await client.post(
                    "/u/alice/upload-stream", content=_chunks(), headers=ORIGIN
                )
                assert chunked_big.status_code == 413
                assert store.in_flight("alice") == 0

                # 3. Per-user concurrency limit -> 503 + Retry-After
                assert store.try_acquire("alice") is True
                busy = await client.get("/u/alice/ping")
                assert busy.status_code == 503
                assert busy.headers.get("retry-after") is not None
                store.release("alice")
                assert store.in_flight("alice") == 0

                # 4. ClientDisconnect while reading upload -> silent 499 + slot released
                from starlette.requests import Request as StarletteRequest

                async def _aborted_stream(self):
                    raise ClientDisconnect()
                    yield b""  # pragma: no cover

                monkeypatch.setattr(StarletteRequest, "stream", _aborted_stream)
                aborted = await client.post("/u/alice/aborted", headers=ORIGIN)
                assert aborted.status_code == 499
                assert store.in_flight("alice") == 0
    finally:
        await db.dispose()


# --- WebSocket proxy contracts ------------------------------------------------


def test_ws_dual_authority_no_origin_401_retry_and_disconnect_cleanup(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.ws_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = f"dsh web: http://127.0.0.1:{upstream.ws_port}/?token=ws1\n"

    async def ws_echo(ws: ServerConnection) -> None:
        async for msg in ws:
            await ws.send(f"echo:{msg}" if isinstance(msg, str) else msg)

    upstream.ws_handler = ws_echo

    store = InMemoryStateStore(in_flight_limit=2)
    app = create_app(
        _settings(tmp_path),
        docker_ping=FakeRuntime().ping,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
    )
    with TestClient(app) as client:
        # Unauthenticated WS -> 401
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect("/u/alice/api/remote.mux", headers=ORIGIN):
                pass
        assert denied.value.status_code == 401

        assert (
            client.post(
                "/login",
                json={"id_number": "alice", "password": "secret"},
                headers=ORIGIN,
            ).status_code
            == 200
        )

        # Cross-user WS -> 403
        with pytest.raises(WebSocketDenialResponse) as denied_other:
            with client.websocket_connect("/u/bob/api/remote.mux", headers=ORIGIN):
                pass
        assert denied_other.value.status_code == 403

        # Happy path: WS handshakes with dial authority (127.0.0.1:<ws_port>), no Origin forwarded.
        with client.websocket_connect(
            "/u/alice/api/remote.mux??mux=1&token=evil",
            headers={"origin": "http://portal.local", "host": "portal.local"},
        ) as sock:
            sock.send_text("hello")
            assert sock.receive_text() == "echo:hello"
            assert store.in_flight("alice") == 1
            assert store.open_streams("alice") == 1
            assert store.active_requests("alice") == 0

        # Abrupt / normal disconnect releases slot and closes upstream WS immediately.
        assert upstream.ws_closed_events[-1].wait(timeout=2)
        assert store.in_flight("alice") == 0
        assert store.open_streams("alice") == 0
        assert store.active_requests("alice") == 0

        ws_req = upstream.ws_requests[-1]
        assert ws_req.path == "/api/remote.mux??mux=1"
        assert "origin" not in ws_req.headers
        assert ws_req.headers["host"] == endpoint.authority
        assert ws_req.headers["x-forwarded-host"] == "portal.local"
        assert (
            ws_req.headers["cookie"]
            == f"dsh-auth-ws=ws-cookie-ws1-{endpoint.authority}"
        )

        # Stale WS cookie -> 401 -> single re-handshake with latest log token -> 101!
        app.state.handshake._cache[("alice", endpoint.authority, endpoint.authority, "http")] = (
            "dsh-auth-ws=stale"
        )
        runtime.logs["alice"] += f"dsh web: http://127.0.0.1:{upstream.ws_port}/?token=ws2\n"
        with client.websocket_connect("/u/alice/api/remote.mux", headers=ORIGIN) as sock2:
            sock2.send_text("after-401")
            assert sock2.receive_text() == "echo:after-401"
        assert store.in_flight("alice") == 0


def test_ws_frame_limit_and_slot_exhaustion_1011(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.ws_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = f"dsh web: http://127.0.0.1:{upstream.ws_port}/?token=ws3\n"

    async def ws_echo(ws: ServerConnection) -> None:
        async for msg in ws:
            await ws.send(msg)

    upstream.ws_handler = ws_echo

    store = InMemoryStateStore(in_flight_limit=1)
    app = create_app(
        _settings(tmp_path),
        docker_ping=FakeRuntime().ping,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
    )
    # Shrink frame cap on WsProxy for fast test while preserving module constant 16 MiB.
    assert WS_MAX_MESSAGE_BYTES == 16 * 1024 * 1024
    assert SSE_QUEUE_MAXSIZE == 64
    assert SSE_KEEPALIVE_SECONDS == 15.0
    app.state.ws_proxy = WsProxy(
        app.state.settings, app.state.handshake, store, max_message_bytes=128
    )

    with TestClient(app) as client:
        assert (
            client.post(
                "/login",
                json={"id_number": "alice", "password": "secret"},
                headers=ORIGIN,
            ).status_code
            == 200
        )

        # Oversized frame closes with 1009 and frees slot.
        with client.websocket_connect("/u/alice/api/remote.mux", headers=ORIGIN) as sock:
            sock.send_text("x" * 200)
            msg = sock.receive()
            assert msg["type"] == "websocket.close"
            assert msg["code"] == 1009
        assert store.in_flight("alice") == 0

        # Slot exhaustion closes with 1011.
        assert store.try_acquire("alice") is True
        with client.websocket_connect("/u/alice/api/remote.mux", headers=ORIGIN) as sock2:
            msg2 = sock2.receive()
            assert msg2["type"] == "websocket.close"
            assert msg2["code"] == 1011
        store.release("alice")
        assert store.in_flight("alice") == 0


# --- Portal & container lifecycle API -----------------------------------------


@pytest.mark.asyncio
async def test_portal_launching_status_launch_restart_and_error_mapping(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    injector = FakeInjector()
    store = InMemoryStateStore()
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=injector,
    )
    main_thread = threading.get_ident()
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                # Unauthenticated / -> /login
                r0 = await client.get("/", follow_redirects=False)
                assert r0.status_code == 303
                assert r0.headers["location"] == "/login"

                await _login(client, "alice")

                # Stopped container -> the launching page; its logic lives in /static/portal.js
                r_home = await client.get("/", follow_redirects=False)
                assert r_home.status_code == 200
                assert "alice" in r_home.text
                assert 'src="/static/portal.js"' in r_home.text
                portal_js = (
                    Path(__file__).resolve().parents[1] / "app" / "static" / "portal.js"
                ).read_text(encoding="utf-8")
                assert "/api/me/container/launch" in portal_js

                st = await client.get("/api/me/container/status")
                assert st.status_code == 200
                assert st.json() == {
                    "status": "stopped",
                    "ready": False,
                    "url": "/u/alice/",
                    "in_flight": 0,
                }
                assert "127.0.0.1" not in st.text
                assert str(upstream.http_port) not in st.text

                # Docker can report running before DSH finishes booting.
                runtime.running["alice"] = endpoint
                runtime.wait_for_ready = asyncio.Event()
                starting = await client.get("/api/me/container/status")
                assert starting.json()["status"] == "starting"
                assert starting.json()["ready"] is False
                assert (await client.get("/", follow_redirects=False)).status_code == 200

                # Launch waits for readiness and renders the preset off the event loop.
                launch = asyncio.create_task(client.post("/api/me/container/launch", headers=ORIGIN))
                try:
                    async with asyncio.timeout(2):
                        while not runtime.ensure_calls:
                            await asyncio.sleep(0.01)
                    assert not launch.done()
                finally:
                    runtime.wait_for_ready.set()
                    launched = await launch
                assert launched.status_code == 200
                assert launched.json() == {
                    "status": "running",
                    "ready": True,
                    "url": "/u/alice/",
                }
                assert injector.calls == ["default"]
                assert all(tid != main_thread for tid in injector.threads)
                assert await store.last_active("alice") is not None

                # Running container -> / redirects directly to /u/alice/
                r_ready = await client.get("/", follow_redirects=False)
                assert r_ready.status_code == 303
                assert r_ready.headers["location"] == "/u/alice/"

                # Restart stops, invalidates handshake cache, re-renders off thread, starts.
                app.state.handshake._cache[("alice", "x", "y", "http")] = "dsh-auth-old=1"
                restarted = await client.post("/api/me/container/restart", headers=ORIGIN)
                assert restarted.status_code == 200
                assert runtime.stop_calls == ["alice"]
                assert "alice" not in {k[0] for k in app.state.handshake._cache}
                assert len(injector.calls) == 2

                # Error mapping (never leaks internal details)
                await runtime.stop("alice")
                runtime.raise_on_ensure = CapacityError("secret host capacity info")
                cap = await client.post("/api/me/container/launch", headers=ORIGIN)
                assert cap.status_code == 503
                assert "secret host" not in cap.text

                runtime.raise_on_ensure = LaunchTimeoutError("secret timeout")
                assert (
                    await client.post("/api/me/container/launch", headers=ORIGIN)
                ).status_code == 504

                runtime.raise_on_ensure = ContainerExitedError("alice", 137)
                assert (
                    await client.post("/api/me/container/launch", headers=ORIGIN)
                ).status_code == 502
    finally:
        await db.dispose()


def test_rewrite_location_handles_malformed_brackets_and_userinfo_bypass() -> None:
    kw = {
        "user_id": "alice",
        "browser_host": "portal.local",
        "dial_authority": "127.0.0.1:41234",
        "proto": "https",
    }
    # Unmatched brackets in Location must not raise ValueError -> 500.
    assert rewrite_location("http://[broken/path?token=x", **kw) == "http://[broken/path?token=x"
    # Userinfo on internal host must still be recognized as internal and stripped of token=.
    assert (
        rewrite_location("http://evil@portal.local/chat?token=leak&x=1", **kw)
        == "https://portal.local/u/alice/chat?x=1"
    )
    # Scheme-with-empty-netloc must strip token= and stay under /u/alice/.
    assert rewrite_location("http:///x?token=leak&ok=1", **kw) == "/u/alice/x?ok=1"


@pytest.mark.asyncio
async def test_upstream_cannot_overwrite_portal_session_cookies(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=tok1\n"

    def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> None:
        if req.raw_target.startswith("/?token="):
            _write_http_response(
                writer, 303, "See Other", [("Set-Cookie", "dsh-auth-sid=ok; Path=/")], b""
            )
            return
        _write_http_response(
            writer,
            200,
            "OK",
            [
                ("Set-Cookie", "openharness_session=pwned; Path=/"),
                ("Set-Cookie", "__Host-openharness_session=pwned2; Path=/; Secure"),
                ("Set-Cookie", "dsh-auth-sid=leak; Path=/"),
                ("Set-Cookie", "ui-theme=light; Path=/"),
            ],
            b"ok",
        )

    upstream.http_handler = handler
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=InMemoryStateStore(),
        preset_injector=FakeInjector(),
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await _login(client, "alice")
                resp = await client.get("/u/alice/check")
                assert resp.status_code == 200
                cookies_out = [c.lower() for c in resp.headers.get_list("set-cookie")]
                assert not any("openharness_session=" in c for c in cookies_out)
                assert not any("dsh-auth-" in c for c in cookies_out)
                assert any("ui-theme=light" in c for c in cookies_out)
                me = await client.get("/api/me")
                assert me.status_code == 200
                assert me.json()["user_id"] == "alice"
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_concurrent_cold_requests_deduplicate_preset_render_and_invalidate_on_502(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.wait_for_ready = asyncio.Event()
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=tok1\n"
    injector = FakeInjector()

    def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> None:
        if req.raw_target.startswith("/?token="):
            _write_http_response(
                writer, 303, "See Other", [("Set-Cookie", "dsh-auth-sid=ok; Path=/")], b""
            )
            return
        _write_http_response(writer, 200, "OK", [], b"ready")

    upstream.http_handler = handler
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=InMemoryStateStore(),
        preset_injector=injector,
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await _login(client, "alice")
                tasks = [asyncio.create_task(client.get(f"/u/alice/p/{i}")) for i in range(5)]
                async with asyncio.timeout(2):
                    while not runtime.ensure_calls:
                        await asyncio.sleep(0.01)
                runtime.wait_for_ready.set()
                resps = await asyncio.gather(*tasks)
                assert [r.status_code for r in resps] == [200] * 5
                assert len(injector.calls) == 1
                assert len(runtime.ensure_calls) == 1

                # Point endpoint at a closed port -> 502 invalidates runtime readiness cache.
                with socket.socket() as closed_sock:
                    closed_sock.bind(("127.0.0.1", 0))
                    closed_port = closed_sock.getsockname()[1]
                runtime.running["alice"] = Endpoint("127.0.0.1", closed_port)
                bad = await client.get("/u/alice/down")
                assert bad.status_code == 502
                assert "alice" in runtime.invalidate_ready_calls
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_streaming_upload_beyond_replay_buffer_and_head_304_no_body(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=tok1\n"

    def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> None:
        if req.raw_target.startswith("/?token="):
            _write_http_response(
                writer, 303, "See Other", [("Set-Cookie", "dsh-auth-sid=ok; Path=/")], b""
            )
            return
        if req.method == "HEAD":
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n")
            return
        if req.raw_target == "/not-modified":
            writer.write(b"HTTP/1.1 304 Not Modified\r\nETag: \"v1\"\r\n\r\n")
            return
        _write_http_response(writer, 200, "OK", [], str(len(req.body)).encode("ascii"))

    upstream.http_handler = handler
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=InMemoryStateStore(),
        preset_injector=FakeInjector(),
    )
    app.state.http_proxy._replay_buffer_bytes = 32  # force streaming body past replay buffer
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await _login(client, "alice")
                payload = b"z" * 1024
                up = await client.post("/u/alice/upload", content=payload, headers=ORIGIN)
                assert up.status_code == 200
                assert up.text == "1024"

                head_resp = await client.head("/u/alice/asset.js")
                assert head_resp.status_code == 200
                assert head_resp.content == b""

                nm = await client.get("/u/alice/not-modified")
                assert nm.status_code == 304
                assert nm.content == b""
    finally:
        await db.dispose()


def test_ws_upstream_oversize_reports_1009_and_rehandshake_backend_error_503(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.ws_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = f"dsh web: http://127.0.0.1:{upstream.ws_port}/?token=ws1\n"

    async def ws_big(ws: ServerConnection) -> None:
        await ws.send("y" * 300)
        await ws.wait_closed()

    upstream.ws_handler = ws_big
    store = InMemoryStateStore(in_flight_limit=2)
    app = create_app(
        _settings(tmp_path),
        docker_ping=FakeRuntime().ping,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
    )
    app.state.ws_proxy = WsProxy(
        app.state.settings, app.state.handshake, store, max_message_bytes=128
    )

    with TestClient(app) as client:
        assert (
            client.post(
                "/login",
                json={"id_number": "alice", "password": "secret"},
                headers=ORIGIN,
            ).status_code
            == 200
        )
        with client.websocket_connect("/u/alice/api/remote.mux", headers=ORIGIN) as sock:
            msg = sock.receive()
            assert msg["type"] == "websocket.close"
            assert msg["code"] == 1009
        assert store.in_flight("alice") == 0

        # Force 401 on WS dial, then fail read_tail_logs with BackendError -> 503.
        app.state.handshake._cache[("alice", endpoint.authority, endpoint.authority, "http")] = (
            "dsh-auth-ws=stale"
        )

        async def _boom(_user_id: str, lines: int = 2000) -> str:
            raise CapacityError("backend down during rehandshake")

        runtime.read_tail_logs = _boom  # type: ignore[method-assign]
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect("/u/alice/api/remote.mux", headers=ORIGIN):
                pass
        assert denied.value.status_code == 503
        assert store.in_flight("alice") == 0


@pytest.mark.asyncio
async def test_upstream_connection_error_returns_502_and_logs_redacted_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with socket.socket() as closed_sock:
        closed_sock.bind(("127.0.0.1", 0))
        closed_port = closed_sock.getsockname()[1]
    endpoint = Endpoint("127.0.0.1", closed_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=tok-secret\n"

    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=InMemoryStateStore(),
        preset_injector=FakeInjector(),
    )
    app.state.handshake._cache[("alice", endpoint.authority, "testserver", "http")] = (
        "dsh-auth-sid=cookie-secret"
    )
    caplog.set_level(logging.WARNING, logger="app.proxy.http_proxy")
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await _login(client, "alice")
                response = await client.get("/u/alice/down?token=query-secret")
                assert response.status_code == 502
                assert response.json() == {"detail": "upstream unavailable"}
    finally:
        await db.dispose()

    assert "upstream HTTP error user=alice method=GET exc=ConnectError" in caplog.text
    assert "cookie-secret" not in caplog.text
    assert "query-secret" not in caplog.text
    assert "tok-secret" not in caplog.text


@pytest.mark.asyncio
async def test_persistent_401_rehandshake_cooldown_prevents_log_storm(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.http_port)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=tok1\n"

    def handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> None:
        if req.raw_target.startswith("/?token="):
            _write_http_response(
                writer, 303, "See Other", [("Set-Cookie", "dsh-auth-sid=v1; Path=/")], b""
            )
            return
        _write_http_response(writer, 401, "Unauthorized", [], b"always-401")

    upstream.http_handler = handler
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=InMemoryStateStore(),
        preset_injector=FakeInjector(),
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await _login(client, "alice")
                # 4 persistent 401 GETs: 1 initial handshake + 1 re-handshake, then cooled down.
                for i in range(4):
                    r = await client.get(f"/u/alice/keep-401/{i}")
                    assert r.status_code == 401
                assert len(upstream.handshake_requests) == 2
                assert len(runtime.read_log_calls) == 2

                # Explicit invalidation (e.g. restart) clears cooldown immediately.
                app.state.handshake.invalidate("alice")
                r_after = await client.get("/u/alice/keep-401/after")
                assert r_after.status_code == 401
                assert len(upstream.handshake_requests) == 4
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_idempotent_get_retries_once_on_stale_pool_connection_but_post_does_not(
    tmp_path: Path,
) -> None:
    endpoint = Endpoint("127.0.0.1", 39999)
    runtime = FakeRuntime(endpoint)
    runtime.running["alice"] = endpoint
    runtime.logs["alice"] = "dsh web: http://127.0.0.1/?token=tok1\n"

    attempts = {"get": 0, "post": 0}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/" and "token=" in request.url.query.decode("latin-1"):
            return httpx.Response(
                303, headers=[("Set-Cookie", "dsh-auth-sid=v1; Path=/")]
            )
        if request.method == "GET":
            attempts["get"] += 1
            if attempts["get"] == 1:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return httpx.Response(200, stream=httpx.ByteStream(b"recovered-get"))
        attempts["post"] += 1
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    proxy_client = httpx.AsyncClient(
        transport=httpx.MockTransport(transport_handler),
        trust_env=False,
        follow_redirects=False,
    )
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    store = InMemoryStateStore()
    app = create_app(
        _settings(tmp_path),
        database=db,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
        proxy_http_client=proxy_client,
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                await _login(client, "alice")
                ok = await client.get("/u/alice/ping")
                assert ok.status_code == 200
                assert ok.content == b"recovered-get"
                assert attempts["get"] == 2
                assert store.in_flight("alice") == 0

                bad = await client.post("/u/alice/submit", content=b"x", headers=ORIGIN)
                assert bad.status_code == 502
                assert attempts["post"] == 1
                assert store.in_flight("alice") == 0
    finally:
        await proxy_client.aclose()
        await db.dispose()


def test_passive_ws_and_sse_reconnects_do_not_wake_sleeping_container_and_streams_share_cap(
    tmp_path: Path, upstream: UpstreamHarness
) -> None:
    endpoint = Endpoint("127.0.0.1", upstream.ws_port)
    runtime = FakeRuntime(endpoint)
    runtime.logs["alice"] = f"dsh web: http://127.0.0.1:{upstream.ws_port}/?token=ws-sleep\n"

    async def ws_echo(ws: ServerConnection) -> None:
        async for msg in ws:
            await ws.send(msg)

    upstream.ws_handler = ws_echo

    def http_handler(req: RecordedHttpRequest, writer: asyncio.StreamWriter) -> bool:
        if req.raw_target.startswith("/?token="):
            _write_http_response(
                writer,
                303,
                "See Other",
                [("Set-Cookie", "dsh-auth-sid=ok; Path=/")],
                b"",
            )
            return True
        _write_http_response(writer, 200, "OK", [("Content-Type", "text/plain")], b"awake")
        return True

    upstream.http_handler = http_handler

    store = InMemoryStateStore(in_flight_limit=1)
    app = create_app(
        _settings(tmp_path),
        docker_ping=FakeRuntime().ping,
        auth=FakeAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=FakeInjector(),
    )
    with TestClient(app) as client:
        assert (
            client.post(
                "/login",
                json={"id_number": "alice", "password": "secret"},
                headers=ORIGIN,
            ).status_code
            == 200
        )

        # Sleeping container: passive WS & EventSource reconnects must get 503 without waking.
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect("/u/alice/api/remote.mux", headers=ORIGIN):
                pass
        assert denied.value.status_code == 503
        assert runtime.ensure_calls == []

        sse_resp = client.get(
            "/u/alice/events",
            headers={"accept": "text/event-stream"},
        )
        assert sse_resp.status_code == 503
        assert runtime.ensure_calls == []

        # Normal HTTP visit wakes/launches the container, switching HTTP endpoint for test.
        runtime.endpoint = Endpoint("127.0.0.1", upstream.http_port)
        awake = client.get("/u/alice/ping")
        assert awake.status_code == 200
        assert awake.text == "awake"
        assert runtime.ensure_calls == ["alice"]

        # Open WS stream consumes the 1-slot cap even though active_requests == 0.
        runtime.running["alice"] = Endpoint("127.0.0.1", upstream.ws_port)
        with client.websocket_connect("/u/alice/api/remote.mux", headers=ORIGIN) as sock:
            sock.send_text("hi")
            assert sock.receive_text() == "hi"
            assert store.open_streams("alice") == 1
            assert store.active_requests("alice") == 0
            assert store.in_flight("alice") == 1

            capped = client.get("/u/alice/ping")
            assert capped.status_code == 503
        assert store.in_flight("alice") == 0
        assert store.open_streams("alice") == 0
