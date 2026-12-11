"""Layer-6 live end-to-end test: browser → Nginx HTTPS → containerised gateway → DSH (opt-in).

The pinned Nginx renders ``deploy/nginx/dsh-portal.conf`` with ``PUBLIC_ORIGIN``,
which sits on the edge network in front of a gateway container started from
the working tree by ``tests/_live_stack.py`` — the topology of
``deploy/docker-compose.dev.yml``, with Secure cookies and HTTPS as on a real
deployment. The test itself is only a browser on this host. Run manually when
Docker and the images are present::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_layer6_nginx_live.py -s -v -rs

The upload and the SSE flood need an upstream that misbehaves on cue, so one
user's "DSH" is a stand-in container. It carries the gateway's own labels and
the name the gateway dials, answers the launch handshake, counts upload bytes
and floods SSE; the gateway reaches it exactly as it reaches a real shell, by
name on the network, and never launches it because it is already running.

The in-flight slot counter is memory inside the gateway and cannot be read from
here; ``tests/test_proxy.py`` covers the accounting offline. What this test
sees instead is the effect: the upstream is dropped when the client goes, the
same user is served again at once, and the gateway's memory does not grow with
the flood.

Everything created is prefixed ``l6live-`` and cleaned up afterwards.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._identity_fixtures import id_number_for
from websockets.asyncio.client import connect as ws_connect

from app.runtime.base import (
    CREATED_AT_LABEL,
    MANAGED_BY,
    MANAGED_BY_LABEL,
    PRESET_HASH_LABEL,
    ROLE_LABEL,
    SHELL_ID_LABEL,
    USER_LABEL,
    container_name,
)
from tests._live_stack import (
    GATEWAY_IMAGE,
    House as _House,
    Stack,
    free_port,
    live_mark,
    start_nginx,
    standing_stack,
)

pytestmark = live_mark

PREFIX = "l6live"
USER_PREFIX = "l6live-"
USER_DSH = f"{USER_PREFIX}a"
USER_STREAM = f"{USER_PREFIX}b"
ADMIN = ("l6live-admin", "L6live-admin-password-0001")
USER_PASSWORD = "L6live-user-password-0001"
# A self-registered account: the sample ID number of GB 11643-1999 and what it becomes.
SIGNUP_ID = "11010519491231002X"
SIGNUP_PASSWORD = "L6live-signup-password-1"
COOKIE = "__Host-openharness_session"  # COOKIE_SECURE=true, so the browser gets the __Host- cookie

# The stand-in for one user's DSH: launch handshake, upload counter, SSE flood.
_STAND_IN = r"""
import asyncio, json, sys

USER = sys.argv[1]
CLOSE = b"Connection: close\r\n\r\n"


async def handle(reader, writer):
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, ConnectionError):
        writer.close()
        return
    lines = head.decode("latin-1").split("\r\n")
    method, target, _proto = lines[0].split(" ", 2)
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()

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
    # ``Connection: close``. Otherwise the gateway's HTTP client pools the
    # connection and may hand the next request (the upload, right after the
    # handshake) to one this server has just closed: a spurious 502.
    if target.startswith("/?token="):
        writer.write(
            b"HTTP/1.1 303 See Other\r\n"
            b"Set-Cookie: dsh-auth-sid=stream-ok; Path=/\r\n"
            b"Location: /\r\nContent-Length: 0\r\n" + CLOSE
        )
        await writer.drain()
        writer.close()
        return

    if target == "/upload":
        payload = json.dumps({"bytes": total_body}).encode("utf-8")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(payload)}\r\n".encode("ascii") + CLOSE + payload
        )
        await writer.drain()
        writer.close()
        return

    if target == "/flood-sse":
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Cache-Control: no-cache\r\n" + CLOSE
        )
        await writer.drain()
        print("SSE-STARTED", flush=True)
        try:
            burst = b"data: " + (b"x" * 16384) + b"\n\n"
            for _ in range(1500):
                writer.write(burst)
                await writer.drain()
                await asyncio.sleep(0.005)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            # The one the test waits for: the gateway let go of its side too.
            print("SSE-CLOSED", flush=True)
            writer.close()
        return

    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n" + CLOSE + b"ok")
    await writer.drain()
    writer.close()


async def main():
    # The line the gateway reads the launch token from, as DSH prints it.
    print(f"dsh web: http://dsh-user-{USER}:3080/?token=stream-tok", flush=True)
    server = await asyncio.start_server(handle, "0.0.0.0", 3080)
    async with server:
        await server.serve_forever()


asyncio.run(main())
"""


class House(_House):
    ADMIN = ADMIN
    USER_PASSWORD = USER_PASSWORD
    USER_PREFIX = USER_PREFIX


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    https_port = free_port()  # fixed before the gateway starts: it is the gateway's PUBLIC_ORIGIN too
    with standing_stack(
        tmp_path_factory.mktemp("l6-live"),
        PREFIX,
        admin=ADMIN,
        gateway_env={
            # As on a real deployment: Secure cookies, and the browser enters through Nginx over HTTPS.
            "COOKIE_SECURE": "true",
            "PUBLIC_ORIGIN": f"https://127.0.0.1:{https_port}",
            "ALLOW_INSECURE_COOKIES": None,
        },
    ) as brought_up:
        brought_up.extras["https_port"] = https_port
        yield brought_up


@pytest.fixture
def house(stack: Stack) -> Iterator[House]:
    brought = House(stack)
    try:
        yield brought
    finally:
        brought.cleanup()


def _start_stand_in(stack: Stack) -> Any:
    """``USER_STREAM``'s "shell", already running: the gateway reuses a running shell as it is."""
    container = stack.client.containers.run(
        GATEWAY_IMAGE,
        ["python", "-u", "-c", _STAND_IN, USER_STREAM],
        name=container_name(USER_STREAM),
        detach=True,
        network=stack.network_open,
        labels={
            MANAGED_BY_LABEL: MANAGED_BY,
            USER_LABEL: USER_STREAM,
            ROLE_LABEL: "default",
            PRESET_HASH_LABEL: "0" * 64,
            SHELL_ID_LABEL: "f" * 32,
            CREATED_AT_LABEL: datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
    )
    deadline = time.monotonic() + 30
    while b"dsh web:" not in container.logs():
        assert time.monotonic() < deadline, container.logs().decode("utf-8", errors="replace")
        time.sleep(0.1)
    return container


async def _await_log(container: Any, marker: bytes, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while marker not in container.logs():
        assert time.monotonic() < deadline, container.logs().decode("utf-8", errors="replace")
        await asyncio.sleep(0.2)


def _gateway_memory_mib(stack: Stack) -> float | None:
    """What the gateway container holds in RAM, counted the way ``docker stats`` does (page cache left out)."""
    memory = stack.gateway.stats(stream=False).get("memory_stats") or {}
    usage = memory.get("usage")
    if not usage:
        return None
    detail = memory.get("stats") or {}
    return (usage - detail.get("total_inactive_file", detail.get("inactive_file", 0))) / (1024 * 1024)


async def _mux_round_trip(url: str, *, ssl: Any, cookie: str, origin: str) -> dict:
    """One request over the multiplexed WebSocket channel, and the frame that answers it."""
    stream_id = f"l6live-{uuid.uuid4().hex[:6]}"
    async with ws_connect(
        url, ssl=ssl, additional_headers={"Cookie": cookie, "Origin": origin}, proxy=None
    ) as ws:
        await ws.send(
            json.dumps(
                {"type": "open", "streamId": stream_id, "endpoint": "mcpManager/watch", "payload": {"args": {}}}
            )
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
            if frame.get("streamId") == stream_id and frame.get("type") in ("item", "error", "end"):
                return frame
    raise AssertionError("the WebSocket stream was never answered")


async def test_nginx_https_full_e2e_dsh_upload_sse_and_ratelimit(
    stack: Stack, house: House, tmp_path: Path
) -> None:
    http_port = free_port()
    _nginx, https_port, context = await asyncio.to_thread(
        start_nginx, stack, tmp_path / "certs", https_port=stack.extras["https_port"], http_port=http_port
    )
    origin = f"https://127.0.0.1:{https_port}"
    async with httpx.AsyncClient(trust_env=False) as client:
        redirect = await client.get(f"http://127.0.0.1:{http_port}/healthz?source=redirect")
        assert redirect.status_code == 301
        assert redirect.headers["location"] == f"{origin}/healthz?source=redirect"
    # Every session of this module is a browser's, and a browser enters through Nginx.
    House.origin, House.tls = origin, context
    await house.add_user(USER_DSH)
    await house.add_user(USER_STREAM)
    stand_in = await asyncio.to_thread(_start_stand_in, stack)

    # 1. Real DSH full lifecycle over Nginx HTTPS
    async with httpx.AsyncClient(base_url=origin, verify=context, trust_env=False, timeout=30.0) as client:
        login = await client.post(
            "/login",
            json={"id_number": id_number_for(USER_DSH), "password": USER_PASSWORD},
            headers={"origin": origin},
        )
        assert login.status_code == 200, login.text[:200]
        assert f"{COOKIE}=" in login.headers.get("set-cookie", "")
        cookie_val = client.cookies.get(COOKIE)
        assert cookie_val is not None

        boot = await house.launch(client, USER_DSH)

        root = await client.get(f"/u/{USER_DSH}/")
        assert root.status_code == 200, root.text[:300]
        match = re.search(
            r'(?:href|src)=["\'](?P<rel>[^"\']*plugins/\?\?[^"\']+)["\']', root.text
        )
        if match:
            rel = html.unescape(match.group("rel")).replace("\\/", "/")
            qq_url = rel if rel.startswith(f"/u/{USER_DSH}/") else f"/u/{USER_DSH}/" + rel.lstrip("./")
        else:
            qq_url = f"/u/{USER_DSH}/plugins/??@deepseek-ai/dsh-client-ui-theme/client.js"
        qq_resp = await client.get(qq_url)
        assert qq_resp.status_code == 200, (qq_url, qq_resp.text[:200])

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
        assert rpc.status_code == 200, rpc.text[:300]
        assert rpc.json().get("result", {}).get("ok") is True, rpc.text[:300]

        answered = await _mux_round_trip(
            f"wss://127.0.0.1:{https_port}/u/{USER_DSH}/api/remote.mux",
            ssl=context,
            cookie=f"{COOKIE}={cookie_val}",
            origin=origin,
        )
        assert answered["type"] == "item", answered

    # 1b. The gateway's own pages over the same Nginx: their stylesheet and script,
    # the sign-in page that needs them, and the admin console at its one address.
    async with httpx.AsyncClient(base_url=origin, verify=context, trust_env=False, timeout=30.0) as pages:
        stylesheet = await pages.get("/static/owh.css")
        assert stylesheet.status_code == 200, stylesheet.text[:200]
        assert stylesheet.headers["content-type"].startswith("text/css")
        assert stylesheet.headers["cache-control"] == "no-cache"
        script = await pages.get("/static/admin.js")
        assert script.status_code == 200, script.text[:200]
        assert "javascript" in script.headers["content-type"]
        assert (await pages.get("/static/no-such-file.js")).status_code == 404
        sign_in = await pages.get("/login")
        assert sign_in.status_code == 200 and "/static/owh.css" in sign_in.text

        admin_login = await pages.post(
            "/login",
            json={"id_number": id_number_for(ADMIN[0]), "password": ADMIN[1]},
            headers={"origin": origin},
        )
        assert admin_login.status_code == 200, admin_login.text[:200]
        moved = await pages.get("/admin/containers", follow_redirects=False)
        assert (moved.status_code, moved.headers["location"]) == (303, "/admin")
        console = await pages.get("/admin")
        assert console.status_code == 200, console.text[:200]
        assert console.headers["cache-control"] == "no-store"
        assert 'src="/static/admin.js"' in console.text
        overview = await pages.get("/api/admin/overview")
        assert overview.status_code == 200 and "companion_online" in overview.text

        # Sign up through Nginx, approve the account in the admin API, then sign in.
        sign_up_page = await pages.get("/register")
        assert sign_up_page.status_code == 200 and 'action="/register"' in sign_up_page.text
        sign_up = await pages.post(
            "/register",
            data={
                "id_number": SIGNUP_ID,
                "full_name": "注册测试",
                "department": "测试部",
                "phone": "13800138000",
                "password": SIGNUP_PASSWORD,
                "password_confirm": SIGNUP_PASSWORD,
            },
            headers={"origin": origin},
        )
        assert (sign_up.status_code, sign_up.headers.get("location")) == (303, "/login?registered=pending")
        accounts = await pages.get("/api/admin/users")
        assert accounts.status_code == 200
        account = next(user for user in accounts.json()["users"] if user["full_name"] == "注册测试")
        assert account["id_number_masked"] == "**************" + SIGNUP_ID[-4:]
        assert account["is_disabled"]
        account_id = account["user_id"]
        assert len(account_id) == 32 and account_id != SIGNUP_ID
        approved = await pages.patch(
            f"/api/admin/users/{account_id}", json={"is_disabled": False}, headers={"origin": origin},
        )
        assert approved.status_code == 200, approved.text[:200]
        signed_up = await pages.post(
            "/login",
            json={"id_number": SIGNUP_ID, "password": SIGNUP_PASSWORD},
            headers={"origin": origin},
        )
        assert signed_up.status_code == 200, signed_up.text[:200]
        assert signed_up.json()["user_id"] == account_id

    # 2. >32 MiB upload + high-rate SSE abrupt disconnect over Nginx HTTPS
    async with httpx.AsyncClient(base_url=origin, verify=context, trust_env=False, timeout=60.0) as stream_client:
        login = await stream_client.post(
            "/login",
            json={"id_number": id_number_for(USER_STREAM), "password": USER_PASSWORD},
            headers={"origin": origin},
        )
        assert login.status_code == 200, login.text[:200]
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
        assert up_resp.status_code == 200, up_resp.text[:200]
        assert up_resp.json() == {"bytes": upload_size}

        # Also verify >300 MiB is rejected with 413 by Nginx (300m aligned).
        stream_cookie = stream_client.cookies.get(COOKIE)
        assert stream_cookie is not None
        r_413, w_413 = await asyncio.open_connection("127.0.0.1", https_port, ssl=context)
        try:
            w_413.write(
                (
                    f"POST /u/{USER_STREAM}/upload HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{https_port}\r\n"
                    f"Origin: {origin}\r\n"
                    f"Cookie: {COOKIE}={stream_cookie}\r\n"
                    f"Content-Length: {301 * 1024 * 1024}\r\n\r\n"
                ).encode("ascii")
            )
            await w_413.drain()
            status_line = await asyncio.wait_for(r_413.readline(), timeout=5)
            assert int(status_line.split()[1]) == 413
        finally:
            w_413.close()

        rss_before = await asyncio.to_thread(_gateway_memory_mib, stack)
        async with stream_client.stream("GET", f"/u/{USER_STREAM}/flood-sse") as sse_resp:
            assert sse_resp.status_code == 200
            assert sse_resp.headers.get("content-type", "").startswith("text/event-stream")
            assert sse_resp.headers.get("x-content-type-options") == "nosniff"
            first_chunk = await anext(sse_resp.aiter_bytes())
            assert b"data: " in first_chunk

        # Client abruptly closed mid-flood: the gateway drops the upstream at once.
        await _await_log(stand_in, b"SSE-CLOSED", timeout=10)
        rss_after = await asyncio.to_thread(_gateway_memory_mib, stack)
        if rss_before is not None and rss_after is not None:
            assert rss_after - rss_before < 64.0, (rss_before, rss_after)
        # And the user's slot is free again: the next request is served, not queued or refused.
        again = await stream_client.get(f"/u/{USER_STREAM}/anything")
        assert again.status_code == 200 and again.text == "ok", again.text[:200]

    # 3. /login rate limit (30r/m + burst=10) returns 429 on rapid flood. /register shares
    #    that budget, so with it spent here the sign-up page is refused as well.
    async with httpx.AsyncClient(base_url=origin, verify=context, trust_env=False, timeout=10.0) as rl_client:
        statuses = [
            (
                await rl_client.post(
                    "/login",
                    json={"id_number": "bad", "password": "bad"},
                    headers={"origin": origin},
                )
            ).status_code
            for _ in range(18)
        ]
        assert 429 in statuses
        assert 429 in [(await rl_client.get("/register")).status_code for _ in range(6)]
    print(
        f"\n[live] nginx https: real DSH shell up in {boot:.1f}s, page + bundle + session/list + WebSocket "
        f"served; gateway's own stylesheet, script, admin console and sign-up served; "
        f"{upload_size // (1024 * 1024)} MiB uploaded and 301 MiB refused with 413; SSE flood "
        f"dropped by the gateway when the client went"
    )
