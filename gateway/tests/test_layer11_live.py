"""Layer-11 live test: built-in LLM metering proxy, quota 429, restart survival, and drain (opt-in).

Not part of the default run. Stands up the production topology from
``deploy/docker-compose.dev.yml`` — docker-socket-proxy, containerized gateway with
``--timeout-graceful-shutdown 15``, Nginx, and real
DSH user containers talking to ``/internal/llm/v1/...``.

Enable with ``OPENHARNESS_LIVE_DOCKER=1``::

    OPENHARNESS_LIVE_DOCKER=1 pytest tests/test_layer11_live.py -s -v
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from docker.errors import ImageNotFound

from app.auth.llm_tokens import LLM_TOKEN_PREFIX
from app.config import LLM_TOKEN_ENV
from app.llm_proxy import UNMETERED_CLIENT_STATUS
from tests._live_stack import (
    House as _House,
    InspectableStubLlm,
    Stack,
    live_mark,
    pinned,
    probes,
    start_nginx,
    standing_stack,
)

pytestmark = live_mark

PREFIX = "l11live"
USER_PREFIX = "l11live-"
ADMIN = ("l11live-admin", "L11live-admin-password-0001")
USER_PASSWORD = "L11live-user-password-0001"
REAL_SUBKEY = "sk-l11live-real-secret"


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    with standing_stack(
        tmp_path_factory.mktemp("l11-live"),
        PREFIX,
        admin=ADMIN,
        stub=InspectableStubLlm,
        subkey=REAL_SUBKEY,
    ) as brought_up:
        yield brought_up


class House(_House):
    ADMIN = ADMIN
    USER_PASSWORD = USER_PASSWORD
    USER_PREFIX = USER_PREFIX


@pytest.fixture
def house(stack: Stack) -> Iterator[House]:
    brought = House(stack)
    try:
        yield brought
    finally:
        brought.cleanup()


# What a shell sends to the metering proxy, run with ``node`` inside the shell itself.
_NODE_LLM_REQUEST = """
(async () => {
  const headers = {
    "Content-Type": "application/json",
    Authorization: "Bearer " + process.env.OWH_TOKEN,
  };
  if (process.env.OWH_XFF) headers["X-Forwarded-For"] = process.env.OWH_XFF;
  const response = await fetch(process.env.OWH_URL, {
    method: "POST",
    headers,
    body: JSON.stringify({
      model: "deepseek-v3",
      stream: false,
      messages: [{ role: "user", content: "hi" }],
    }),
  });
  const text = await response.text();
  console.log(JSON.stringify({ status: response.status, body: text.slice(0, 600) }));
})().catch((error) => {
  console.error(String(error));
  process.exit(1);
});
"""


def _env(container: Any) -> dict[str, str]:
    return dict(item.split("=", 1) for item in container.attrs["Config"]["Env"])


def _llm_from(
    container: Any, url: str, token: str, *, xff: str | None = None
) -> dict[str, Any]:
    environment = {"OWH_URL": url, "OWH_TOKEN": token}
    if xff is not None:
        environment["OWH_XFF"] = xff
    exit_code, output = container.exec_run(["node", "-e", _NODE_LLM_REQUEST], environment=environment)
    assert exit_code == 0, output
    return json.loads(output.decode("utf-8").strip().splitlines()[-1])


async def test_real_dsh_metering_zero_key_exposure_quota_and_restart_survival(
    stack: Stack, house: House
) -> None:
    user = f"{USER_PREFIX}alice"
    await house.add_user(user)
    async with house.session(user) as client:
        await house.launch(client, user)
        dsh = house.dsh(user)
        container = house.container(user)
        env = _env(container)
        assert env[LLM_TOKEN_ENV].startswith(LLM_TOKEN_PREFIX)
        assert "OPENHARNESS_LLM_SUBKEY" not in env
        assert REAL_SUBKEY not in json.dumps(env)

        patch_text = (stack.data / "rendered" / "users" / user / "cordis.patch.yml").read_text(encoding="utf-8")
        assert "http://gateway:8080/internal/llm/v1" in patch_text
        assert LLM_TOKEN_ENV in patch_text
        assert REAL_SUBKEY not in patch_text

        # 1. Real DSH turn: upstream gets real subkey, DSH & ledger record matching numbers
        stack.llm.reset("ok")
        turn1 = await dsh.turn("OWH_L11_CHAT")
        summary1 = probes.turn_summary(turn1, stack.llm, "OWH_L11_CHAT")
        assert not summary1["failures"], summary1

        cached = probes.LLM_USAGE["prompt_tokens_details"]["cached_tokens"]
        expected_dsh = {
            "inputTokens": probes.LLM_USAGE["prompt_tokens"] - cached,
            "outputTokens": probes.LLM_USAGE["completion_tokens"],
            "totalTokens": probes.LLM_USAGE["total_tokens"],
            "cacheReadTokens": cached,
        }
        assert any(
            all(u["usage"].get(k) == v for k, v in expected_dsh.items())
            for u in summary1["usage"]
        ), summary1["usage"]
        assert all(
            req["authorization"] == f"Bearer {REAL_SUBKEY}"
            for req in stack.llm.agent_requests("OWH_L11_CHAT")
        )

        # Wait briefly for async usage writer commit and verify via Admin API
        async with house.session(ADMIN[0], password=ADMIN[1]) as admin:
            deadline = time.monotonic() + 5.0
            usage_body: dict[str, Any] = {}
            while time.monotonic() < deadline:
                usage_resp = await admin.get(f"/api/admin/llm/usage?user_id={user}")
                assert usage_resp.status_code == 200
                usage_body = usage_resp.json()
                if usage_body["summary"]["request_count"] >= 2:
                    break
                await asyncio.sleep(0.1)
            assert usage_body["summary"]["request_count"] >= 2, usage_body
            item0 = usage_body["items"][0]
            assert item0["prompt_tokens"] == probes.LLM_USAGE["prompt_tokens"]
            assert item0["cached_tokens"] == cached
            assert item0["completion_tokens"] == probes.LLM_USAGE["completion_tokens"]
            assert item0["total_tokens"] == probes.LLM_USAGE["total_tokens"]

            # 2. Set daily quota below used -> DSH fails fast with QUOTA and 0 retries
            set_quota = await admin.put(
                f"/api/admin/quotas/user/{user}",
                json={"daily_limit_tokens": 1000, "monthly_limit_tokens": None},
            )
            assert set_quota.status_code == 200, set_quota.text

        before_reqs = len(stack.llm.requests)
        turn_blocked = await dsh.turn("OWH_L11_QUOTA")
        failures = probes.find_failures(turn_blocked["records"])
        assert any(f.get("code") == "QUOTA" for f in failures), failures
        assert not [r for _, r in probes.walk(turn_blocked["records"]) if isinstance(r, dict) and r.get("type") == "llm/retry"]
        assert len(stack.llm.requests) == before_reqs

        # 3. Gateway restart: unrebuilt container still authenticates and succeeds once quota lifted
        async with house.session(ADMIN[0], password=ADMIN[1]) as admin:
            del_quota = await admin.delete(f"/api/admin/quotas/user/{user}")
            assert del_quota.status_code == 200
        count_before_restart = usage_body["summary"]["request_count"]

        stack.gateway.restart(timeout=15)
        await asyncio.to_thread(stack.await_healthy)
        stack.llm.reset("ok")
        turn_after = await dsh.turn("OWH_L11_RESTART")
        assert not probes.find_failures(turn_after["records"]), turn_after["records"]

        async with house.session(ADMIN[0], password=ADMIN[1]) as admin:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                after_resp = await admin.get(f"/api/admin/llm/usage?user_id={user}")
                if after_resp.json()["summary"]["request_count"] > count_before_restart:
                    break
                await asyncio.sleep(0.1)
            assert after_resp.json()["summary"]["request_count"] > count_before_restart


async def test_spoofing_and_nginx_block_internal_llm_endpoint(
    stack: Stack, house: House, tmp_path: Path
) -> None:
    own, other = f"{USER_PREFIX}own", f"{USER_PREFIX}other"
    for username in (own, other):
        await house.add_user(username)
    async with house.session(own) as c_own, house.session(other) as c_other:
        await house.launch(c_own, own)
        await house.launch(c_other, other)
        mine, theirs = house.container(own), house.container(other)
        own_token = _env(mine)[LLM_TOKEN_ENV]
        own_ip = mine.attrs["NetworkSettings"]["Networks"][stack.network_open]["IPAddress"]
        endpoint = "http://gateway:8080/internal/llm/v1/chat/completions"

        # Cross-container spoofing rejected
        assert _llm_from(theirs, endpoint, own_token)["status"] == 403
        assert _llm_from(theirs, endpoint, own_token, xff=own_ip)["status"] == 403
        assert _llm_from(mine, endpoint, f"{LLM_TOKEN_PREFIX}user.{own}.default.{'0'*16}.{'0'*64}")["status"] == 401

    # Nginx blocks /internal/llm/... from outside
    try:
        stack.client.images.get(pinned("NGINX_IMAGE"))
    except ImageNotFound:
        return
    _nginx, https_port, context = await asyncio.to_thread(start_nginx, stack, tmp_path / "certs")
    async with httpx.AsyncClient(
        base_url=f"https://127.0.0.1:{https_port}", verify=context, trust_env=False, timeout=30.0
    ) as outsider:
        blocked = await outsider.post("/internal/llm/v1/chat/completions", json={})
        assert blocked.status_code == 403


async def test_graceful_drain_on_sigterm_with_inflight_slow_stream(
    stack: Stack, house: House
) -> None:
    user = f"{USER_PREFIX}drain"
    await house.add_user(user)
    async with house.session(user) as client:
        await house.launch(client, user)
        dsh = house.dsh(user)

        # Complete one normal turn first so we verify its usage survives drain
        stack.llm.reset("ok")
        ok_turn = await dsh.turn("OWH_L11_BEFORE_DRAIN")
        assert not probes.find_failures(ok_turn["records"])

        async with house.session(ADMIN[0], password=ADMIN[1]) as admin:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                r = await admin.get(f"/api/admin/llm/usage?user_id={user}")
                if r.json()["summary"]["request_count"] >= 2:
                    break
                await asyncio.sleep(0.1)
            completed_before = r.json()["summary"]["request_count"]
            tokens_before = r.json()["summary"]["total_tokens"]
            assert completed_before >= 2
            assert r.json()["summary"]["unmetered_count"] == 0

        # Start a 30s slow stream (> 15s uvicorn graceful drain)
        stack.llm.reset("slow")
        stack.llm.hold = 30.0
        before_reqs = len(stack.llm.requests)
        inflight_task = asyncio.create_task(dsh.turn("OWH_L11_SLOW_DRAIN"))
        deadline = time.monotonic() + 15.0
        while len(stack.llm.requests) == before_reqs:
            assert time.monotonic() < deadline
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.6)

        # Send SIGTERM via Docker stop(timeout=20): uvicorn drains 15s + lifespan < 3s
        t_stop = time.monotonic()
        await asyncio.to_thread(stack.gateway.stop, timeout=20)
        stop_elapsed = time.monotonic() - t_stop
        await asyncio.to_thread(stack.gateway.reload)
        exit_code = stack.gateway.attrs["State"]["ExitCode"]

        # Cancel background turn task cleanly
        inflight_task.cancel()
        try:
            await inflight_task
        except (asyncio.CancelledError, Exception):
            pass

        assert stop_elapsed < 19.5, f"gateway did not exit within bounded drain ({stop_elapsed:.2f}s)"
        assert exit_code == 0, stack.gateway.logs(tail=40).decode("utf-8", errors="replace")

        # Stop the DSH container before bringing the gateway back up so DSH's 5x TRANSPORT
        # retry loop does not reconnect and create an extra turn before we check SQLite.
        await asyncio.to_thread(house.container(user).stop, timeout=5)

        # Bring gateway back up to inspect SQLite: completed turns saved in full, and the
        # slow stream cancelled at the drain deadline saved as a 0-token unmetered row
        await asyncio.to_thread(stack.gateway.start)
        await asyncio.to_thread(stack.await_healthy)
        async with house.session(ADMIN[0], password=ADMIN[1]) as admin:
            after = (await admin.get(f"/api/admin/llm/usage?user_id={user}")).json()
        completed = [item for item in after["items"] if item["status_code"] == 200]
        cut = [item for item in after["items"] if item["status_code"] == UNMETERED_CLIENT_STATUS]
        assert len(completed) == completed_before
        assert cut, after["items"]
        assert all(item["total_tokens"] == 0 for item in cut), cut
        assert after["summary"]["total_tokens"] == tokens_before
        assert after["summary"]["unmetered_count"] == len(cut)
        print(
            f"\n[live] graceful drain exited in {stop_elapsed:.2f}s (exit_code={exit_code}), "
            f"completed_rows={completed_before}, unmetered_rows={len(cut)}"
        )
