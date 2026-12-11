"""Layer-5 live test: the gateway's prefix proxy against a real DSH container (opt-in).

The gateway runs where it does in production — a container on the Docker
network, started from the working tree by ``tests/_live_stack.py`` — and the
test is only a browser: login, launch, the page, a plugin bundle, one RPC and
the WebSocket channel, all through ``/u/<user>/``. Run manually when Docker and
the images are present::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_proxy_live.py -s -v -rs

Everything it creates is named ``l5live-*`` or ``dsh-user-l5live-*`` and cleaned up afterwards.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import time
import uuid
from collections.abc import Iterator

import httpx
import pytest

from tests._identity_fixtures import id_number_for
from websockets.asyncio.client import connect as ws_connect

from tests._live_stack import House as _House, Stack, live_mark, standing_stack

pytestmark = live_mark

PREFIX = "l5live"
USER_PREFIX = "l5live-"
USER_ID = f"{USER_PREFIX}a"
ADMIN = ("l5live-admin", "L5live-admin-password-0001")
USER_PASSWORD = "L5live-user-password-0001"
COOKIE = "openharness_session"  # the stack's hands reach the gateway over plain loopback HTTP


class House(_House):
    ADMIN = ADMIN
    USER_PASSWORD = USER_PASSWORD
    USER_PREFIX = USER_PREFIX


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    with standing_stack(tmp_path_factory.mktemp("l5-live"), PREFIX, admin=ADMIN) as brought_up:
        yield brought_up


@pytest.fixture
def house(stack: Stack) -> Iterator[House]:
    brought = House(stack)
    try:
        yield brought
    finally:
        brought.cleanup()


async def test_end_to_end_gateway_proxy_against_real_dsh(stack: Stack, house: House) -> None:
    await house.add_user(USER_ID)
    origin = stack.base
    async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=30.0) as client:
        login = await client.post(
            "/login",
            json={"id_number": id_number_for(USER_ID), "password": USER_PASSWORD},
            headers={"origin": origin},
        )
        assert login.status_code == 200, login.text
        cookie_val = client.cookies.get(COOKIE)
        assert cookie_val is not None

        # The launching page's logic lives in /static/portal.js; the gateway serves that file too.
        launching = await client.get("/")
        assert launching.status_code == 200
        assert 'src="/static/portal.js"' in launching.text
        script = await client.get("/static/portal.js")
        assert script.status_code == 200, script.text[:200]
        assert "/api/me/container/launch" in script.text

        boot = await house.launch(client, USER_ID)

        root = await client.get(f"/u/{USER_ID}/")
        assert root.status_code == 200, root.text[:300]
        assert "dsh-auth-" not in root.headers.get("set-cookie", "").lower()

        match = re.search(r'(?:href|src)=["\'](?P<rel>[^"\']*plugins/\?\?[^"\']+)["\']', root.text)
        if match:
            rel = html.unescape(match.group("rel")).replace("\\/", "/")
            qq_url = rel if rel.startswith(f"/u/{USER_ID}/") else f"/u/{USER_ID}/" + rel.lstrip("./")
        else:
            qq_url = f"/u/{USER_ID}/plugins/??@deepseek-ai/dsh-client-ui-theme/client.js"
        qq_resp = await client.get(qq_url)
        assert qq_resp.status_code == 200, (qq_url, qq_resp.text[:200])

        rpc = await client.post(
            f"/u/{USER_ID}/api/session/list",
            json={
                "type": "client-request",
                "rpcId": "l5-live-probe",
                "method": "session/list",
                "payload": {"args": {"_request": {}}},
            },
            headers={"origin": origin},
        )
        assert rpc.status_code == 200, rpc.text[:300]
        assert rpc.json().get("result", {}).get("ok") is True, rpc.text[:300]

        # The WebSocket channel carries a real request both ways: one stream,
        # opened and answered on DSH's own multiplexed protocol.
        stream_id = f"l5live-{uuid.uuid4().hex[:6]}"
        async with ws_connect(
            f"ws://127.0.0.1:{stack.port}/u/{USER_ID}/api/remote.mux",
            additional_headers={"Cookie": f"{COOKIE}={cookie_val}", "Origin": origin},
            proxy=None,
        ) as ws:
            await ws.send(
                json.dumps(
                    {
                        "type": "open",
                        "streamId": stream_id,
                        "endpoint": "mcpManager/watch",
                        "payload": {"args": {}},
                    }
                )
            )
            answer = None
            deadline = time.monotonic() + 20
            while answer is None and time.monotonic() < deadline:
                frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if frame.get("streamId") == stream_id and frame.get("type") in ("item", "error", "end"):
                    answer = frame
            assert answer is not None and answer["type"] == "item", answer
            assert isinstance(answer["value"], list), answer

        # The stopped shell is started again through the gateway itself, and on
        # the way the gateway looks its network up: in production the engine is
        # reached only through the socket proxy, so this is where that lookup
        # is proven to pass it.
        shell_id = house.container(USER_ID).id
        started = time.monotonic()
        restarted = await client.post("/api/me/container/restart", headers={"Origin": origin})
        warm = time.monotonic() - started
        assert restarted.status_code == 200, restarted.text[:300]
        assert house.container(USER_ID).id == shell_id  # started again, not rebuilt
        woke = await client.get(f"/u/{USER_ID}/")
        assert woke.status_code == 200, woke.text[:300]
    print(
        f"\n[live] shell up in {boot:.1f}s, warm wake through the socket proxy in {warm:.1f}s; "
        f"page, plugin bundle, session/list and a WebSocket stream all served through /u/{USER_ID}/"
    )
