"""Layer-6 live end-to-end test through real Nginx HTTPS + uvicorn gateway + DSH (opt-in).

Run manually when Docker + ``openharness-dsh:dsh-v0.2.2-rc.5`` + ``nginx:1.27-alpine``
are available::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_layer6_nginx_live.py -s -v

Mounts the unmodified ``deploy/nginx/dsh-portal.conf`` into ``nginx:1.27-alpine``.
Everything created is prefixed ``l6live-`` and cleaned up afterwards.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import docker
import httpx
import pytest
import uvicorn
from docker.errors import DockerException, ImageNotFound, NotFound
from websockets.asyncio.client import connect as ws_connect

from app.auth.base import AuthProvider, UserIdentity
from app.config import Settings
from app.db.database import create_database
from app.main import create_app
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.runtime.base import (
    MANAGED_BY,
    USER_LABEL,
    Endpoint,
    InMemoryStateStore,
    ManagedContainer,
    RuntimeBackend,
    container_name,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend

pytestmark = pytest.mark.skipif(
    not os.environ.get("OPENHARNESS_LIVE_DOCKER"),
    reason="starts real Nginx & DSH containers; set OPENHARNESS_LIVE_DOCKER=1 to run",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DSH_IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
NGINX_IMAGE = "nginx:1.27-alpine"
NGINX_CONTAINER = "l6live-nginx"
USER_DSH = "l6live-a"
USER_STREAM = "l6live-b"


class _LiveAuth(AuthProvider):
    def __init__(self) -> None:
        self.users = {
            USER_DSH: UserIdentity(USER_DSH, USER_DSH, "default", False),
            USER_STREAM: UserIdentity(USER_STREAM, USER_STREAM, "default", False),
        }

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        if password == "live-pass":
            return self.users.get(username)
        return None

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        return self.users.get(user_id)


def _is_ours(container: object, user_id: str) -> bool:
    labels = getattr(container, "attrs", {}).get("Config", {}).get("Labels") or {}
    return labels.get("managed-by") == MANAGED_BY and labels.get(USER_LABEL) == user_id


def _cleanup(client: docker.DockerClient) -> None:
    try:
        client.containers.get(NGINX_CONTAINER).remove(force=True)
    except NotFound:
        pass
    for uid in (USER_DSH, USER_STREAM):
        try:
            container = client.containers.get(container_name(uid))
            if _is_ours(container, uid):
                container.remove(force=True, v=True)
        except NotFound:
            pass
        try:
            volume = client.volumes.get(volume_name(uid))
            if (volume.attrs.get("Labels") or {}).get("managed-by") == MANAGED_BY:
                volume.remove(force=True)
        except NotFound:
            pass


def _free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _ensure_port_8080_free() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if sock.connect_ex(("127.0.0.1", 8080)) == 0:
            pytest.skip("host port 8080 is already bound; dsh-portal.conf targets gateway:8080")


def _rss_mib() -> float | None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        proc = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(proc, ctypes.byref(counters), counters.cb):
            return counters.WorkingSetSize / (1024 * 1024)
        return None
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0
    except OSError:
        return None
    return None


@pytest.fixture(scope="module")
def live_docker() -> Iterator[docker.DockerClient]:
    try:
        client = docker.from_env(timeout=30)
        client.ping()
    except DockerException as exc:
        pytest.skip(f"Docker engine unreachable: {exc}")
    for image in (DSH_IMAGE, NGINX_IMAGE):
        try:
            client.images.get(image)
        except ImageNotFound:
            pytest.skip(f"{image} is not present locally")
    if not (REPO_ROOT / "data" / "presets" / "default" / "preset.yaml").is_file():
        pytest.skip("data/presets/default/preset.yaml is missing")
    _cleanup(client)
    yield client
    _cleanup(client)
    client.close()


class _HybridRuntime(RuntimeBackend):
    """Routes ``USER_DSH`` to real DockerBackend and ``USER_STREAM`` to a local test upstream."""

    def __init__(self, docker_backend: DockerBackend, stream_endpoint: Endpoint) -> None:
        self._docker = docker_backend
        self._stream_endpoint = stream_endpoint

    async def ensure_running(
        self, user_id: str, *, role: str, spec: object
    ) -> Endpoint:
        if user_id == USER_STREAM:
            return self._stream_endpoint
        return await self._docker.ensure_running(user_id, role=role, spec=spec)  # type: ignore[arg-type]

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        if user_id == USER_STREAM:
            return self._stream_endpoint
        return await self._docker.get_endpoint(user_id)

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        if user_id == USER_STREAM:
            return self._stream_endpoint
        return await self._docker.get_ready_endpoint(user_id)

    async def read_tail_logs(self, user_id: str, lines: int = 2000) -> str:
        if user_id == USER_STREAM:
            return f"dsh web: {self._stream_endpoint.base_url}/?token=stream-tok\n"
        return await self._docker.read_tail_logs(user_id, lines)

    async def stop(self, user_id: str) -> None:
        if user_id != USER_STREAM:
            await self._docker.stop(user_id)

    async def remove(self, user_id: str) -> None:
        if user_id != USER_STREAM:
            await self._docker.remove(user_id)

    async def list_managed(self) -> list[ManagedContainer]:
        return await self._docker.list_managed()

    async def ping(self) -> None:
        await self._docker.ping()

    def invalidate_ready(self, user_id: str) -> None:
        self._docker.invalidate_ready(user_id)

    async def aclose(self) -> None:
        await self._docker.aclose()


class _StreamUpstream:
    """Minimal raw TCP HTTP/SSE upstream for upload > 32 MiB & high-rate SSE backpressure."""

    def __init__(self) -> None:
        self.port: int = 0
        self.sse_closed = threading.Event()
        self.sse_started = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        ready = threading.Event()

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError):
                writer.close()
                return
            lines = head.decode("latin-1").split("\r\n")
            method, target, _proto = lines[0].split(" ", 2)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            total_body = 0
            if "content-length" in headers:
                remaining = int(headers["content-length"])
                while remaining > 0:
                    chunk = await reader.read(min(65536, remaining))
                    if not chunk:
                        break
                    total_body += len(chunk)
                    remaining -= len(chunk)
            elif headers.get("transfer-encoding", "").lower() == "chunked":
                while True:
                    size_line = await reader.readline()
                    if not size_line:
                        break
                    size = int(size_line.strip().split(b";", 1)[0], 16)
                    if size == 0:
                        await reader.readline()
                        break
                    data = await reader.readexactly(size)
                    total_body += len(data)
                    await reader.readexactly(2)

            # Every response is followed by ``writer.close()``, so each one announces
            # ``Connection: close``. Otherwise the gateway's HTTP client pools the connection
            # and may hand the next request (the upload, right after the handshake) to one
            # this server has just closed: a spurious 502.
            if target.startswith("/?token="):
                writer.write(
                    b"HTTP/1.1 303 See Other\r\n"
                    b"Set-Cookie: dsh-auth-sid=stream-ok; Path=/\r\n"
                    b"Location: /\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                writer.close()
                return

            if target == "/upload":
                payload = json.dumps({"bytes": total_body}).encode("utf-8")
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + payload
                )
                await writer.drain()
                writer.close()
                return

            if target == "/flood-sse":
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Cache-Control: no-cache\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                self.sse_started.set()
                try:
                    burst = b"data: " + (b"x" * 16384) + b"\n\n"
                    for _ in range(1500):
                        writer.write(burst)
                        await writer.drain()
                        await asyncio.sleep(0.005)
                except (ConnectionError, asyncio.CancelledError):
                    pass
                finally:
                    self.sse_closed.set()
                    writer.close()
                return

            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
            writer.close()

        async def main() -> None:
            self._loop = asyncio.get_running_loop()
            self._server = await asyncio.start_server(handle, "127.0.0.1", 0)
            self.port = int(self._server.sockets[0].getsockname()[1])
            ready.set()
            async with self._server:
                try:
                    await self._server.serve_forever()
                except asyncio.CancelledError:
                    pass

        self._thread = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
        self._thread.start()
        ready.wait(timeout=5)

    def stop(self) -> None:
        if self._loop and self._server:
            self._loop.call_soon_threadsafe(self._server.close)
        if self._thread:
            self._thread.join(timeout=3)


async def test_nginx_https_full_e2e_dsh_upload_sse_and_ratelimit(
    live_docker: docker.DockerClient, tmp_path: Path
) -> None:
    _ensure_port_8080_free()
    https_port = _free_port()
    http_port = _free_port()
    origin = f"https://127.0.0.1:{https_port}"

    cert_dir = tmp_path / "certs"
    subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "gen_self_signed_cert.py"),
            "--out-dir",
            str(cert_dir),
        ],
        check=True,
    )
    ssl_ctx = ssl.create_default_context(cafile=str(cert_dir / "portal.crt"))

    stream_upstream = _StreamUpstream()
    stream_upstream.start()
    nginx_container = None
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 'live6.db').as_posix()}")
    store = InMemoryStateStore()
    settings = Settings(
        data_dir=tmp_path,
        presets_dir=REPO_ROOT / "data" / "presets",
        cookie_secure=True,
        max_body_mb=300,
        container_start_timeout_seconds=120,
        public_origin=origin,
    )
    docker_backend = DockerBackend(settings, secrets=lambda _name: "sk-live-dummy")
    runtime = _HybridRuntime(docker_backend, Endpoint("127.0.0.1", stream_upstream.port))
    injector = PresetInjector(
        PresetManager(REPO_ROOT / "data" / "presets"), tmp_path / "rendered"
    )
    app = create_app(
        settings,
        database=db,
        auth=_LiveAuth(),
        runtime=runtime,
        state_store=store,
        preset_injector=injector,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=8080,
            log_level="warning",
            access_log=False,
            # Windows only (PIT-006): a peer whose FIN is followed at once by an RST, which
            # is what Nginx sends when the client aborts the SSE flood below, can make the
            # stdlib skip a connection's detach from the server. uvicorn would then wait in
            # ``wait_closed()`` forever; this bound turns that into a logged error and a
            # normal shutdown.
            timeout_graceful_shutdown=5,
        )
    )
    serve_task = asyncio.create_task(server.serve())
    try:
        for _ in range(60):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        nginx_container = live_docker.containers.run(
            NGINX_IMAGE,
            name=NGINX_CONTAINER,
            detach=True,
            extra_hosts={"gateway": "host-gateway"},
            ports={"443/tcp": ("127.0.0.1", https_port), "80/tcp": ("127.0.0.1", http_port)},
            volumes={
                str((REPO_ROOT / "deploy" / "nginx" / "dsh-portal.conf").resolve()): {
                    "bind": "/etc/nginx/conf.d/default.conf",
                    "mode": "ro",
                },
                str(cert_dir.resolve()): {
                    "bind": "/etc/nginx/certs",
                    "mode": "ro",
                },
            },
        )
        exit_code, test_out = nginx_container.exec_run("nginx -t")
        assert exit_code == 0, test_out.decode("utf-8", errors="replace")

        # Wait until Nginx TLS listener responds to /healthz.
        async with httpx.AsyncClient(
            base_url=origin, verify=ssl_ctx, trust_env=False, timeout=30.0
        ) as client:
            for _ in range(40):
                try:
                    hz = await client.get("/healthz")
                    if hz.status_code == 200:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.1)
            else:
                raise AssertionError("Nginx HTTPS /healthz did not come up")

            # 1. Real DSH full lifecycle over Nginx HTTPS
            login = await client.post(
                "/login",
                json={"username": USER_DSH, "password": "live-pass"},
                headers={"origin": origin},
            )
            assert login.status_code == 200
            assert "__Host-openharness_session=" in login.headers.get("set-cookie", "")
            cookie_val = client.cookies.get("__Host-openharness_session")
            assert cookie_val is not None

            launched = await client.post(
                "/api/me/container/launch", headers={"origin": origin}
            )
            assert launched.status_code == 200
            assert launched.json()["ready"] is True

            root = await client.get(f"/u/{USER_DSH}/")
            assert root.status_code == 200
            match = re.search(
                r'(?:href|src)=["\'](?P<rel>[^"\']*plugins/\?\?[^"\']+)["\']', root.text
            )
            if match:
                rel = html.unescape(match.group("rel")).replace("\\/", "/")
                qq_url = rel if rel.startswith(f"/u/{USER_DSH}/") else f"/u/{USER_DSH}/" + rel.lstrip("./")
            else:
                qq_url = f"/u/{USER_DSH}/plugins/??@deepseek-ai/dsh-client-ui-theme/client.js"
            qq_resp = await client.get(qq_url)
            assert qq_resp.status_code == 200

            rpc = await client.post(
                f"/u/{USER_DSH}/api/session/list",
                json={
                    "type": "client-request",
                    "rpcId": "l6-live-probe",
                    "method": "session/list",
                    "payload": {"args": {"_request": {}}},
                },
                headers={"origin": origin},
            )
            assert rpc.status_code == 200
            assert rpc.json().get("result", {}).get("ok") is True

            async with ws_connect(
                f"wss://127.0.0.1:{https_port}/u/{USER_DSH}/api/remote.mux",
                ssl=ssl_ctx,
                additional_headers={
                    "Cookie": f"__Host-openharness_session={cookie_val}",
                    "Origin": origin,
                },
                proxy=None,
            ) as ws:
                assert store.in_flight(USER_DSH) == 1
                await ws.send(json.dumps({"type": "ping"}))

            await asyncio.sleep(0.05)
            assert store.in_flight(USER_DSH) == 0

        # 2. >32 MiB upload + high-rate SSE abrupt disconnect over Nginx HTTPS
        async with httpx.AsyncClient(
            base_url=origin, verify=ssl_ctx, trust_env=False, timeout=60.0
        ) as stream_client:
            await stream_client.post(
                "/login",
                json={"username": USER_STREAM, "password": "live-pass"},
                headers={"origin": origin},
            )
            upload_size = 35 * 1024 * 1024

            async def _gen_35m() -> AsyncIterator[bytes]:
                block = b"a" * (1024 * 1024)
                for _ in range(35):
                    yield block

            up_resp = await stream_client.post(
                f"/u/{USER_STREAM}/upload",
                content=_gen_35m(),
                headers={"origin": origin, "content-length": str(upload_size)},
            )
            assert up_resp.status_code == 200
            assert up_resp.json() == {"bytes": upload_size}

            # Also verify >300 MiB is rejected with 413 by Nginx (300m aligned).
            stream_cookie = stream_client.cookies.get("__Host-openharness_session")
            assert stream_cookie is not None
            r_413, w_413 = await asyncio.open_connection("127.0.0.1", https_port, ssl=ssl_ctx)
            try:
                w_413.write(
                    (
                        f"POST /u/{USER_STREAM}/upload HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{https_port}\r\n"
                        f"Origin: {origin}\r\n"
                        f"Cookie: __Host-openharness_session={stream_cookie}\r\n"
                        f"Content-Length: {301 * 1024 * 1024}\r\n\r\n"
                    ).encode("ascii")
                )
                await w_413.drain()
                status_line = await asyncio.wait_for(r_413.readline(), timeout=5)
                assert int(status_line.split()[1]) == 413
            finally:
                w_413.close()

            rss_before = _rss_mib()
            async with stream_client.stream("GET", f"/u/{USER_STREAM}/flood-sse") as sse_resp:
                assert sse_resp.status_code == 200
                assert sse_resp.headers.get("content-type", "").startswith("text/event-stream")
                assert sse_resp.headers.get("x-content-type-options") == "nosniff"
                first_chunk = await anext(sse_resp.aiter_bytes())
                assert b"data: " in first_chunk
                assert store.in_flight(USER_STREAM) == 1

            # Client abruptly closed mid-flood: upstream must stop and slot must zero out.
            async with asyncio.timeout(5):
                while store.in_flight(USER_STREAM):
                    await asyncio.sleep(0.02)
            assert stream_upstream.sse_closed.wait(timeout=5)
            rss_after = _rss_mib()
            if rss_before is not None and rss_after is not None:
                assert rss_after - rss_before < 64.0

        # 3. /login rate limit (30r/m + burst=10) returns 429 on rapid flood
        async with httpx.AsyncClient(
            base_url=origin, verify=ssl_ctx, trust_env=False, timeout=10.0
        ) as rl_client:
            statuses = [
                (
                    await rl_client.post(
                        "/login",
                        json={"username": "bad", "password": "bad"},
                        headers={"origin": origin},
                    )
                ).status_code
                for _ in range(18)
            ]
            assert 429 in statuses
    finally:
        if nginx_container is not None:
            try:
                nginx_container.remove(force=True)
            except NotFound:
                pass
        # Bounded, so that a shutdown that does hang fails the test instead of blocking the run.
        server.should_exit = True
        try:
            async with asyncio.timeout(30):
                await serve_task
        finally:
            stream_upstream.stop()
            await db.dispose()
