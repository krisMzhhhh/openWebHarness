"""Layer-11 live test: built-in LLM metering proxy, quota 429, restart survival, and drain (opt-in).

Not part of the default run. Stands up the production topology from
``deploy/docker-compose.dev.yml`` — docker-socket-proxy, containerized gateway in
``docker_network`` mode with ``--timeout-graceful-shutdown 15``, Nginx, and real
DSH user containers talking to ``/internal/llm/v1/...``.

Enable with ``OPENHARNESS_LIVE_DOCKER=1``::

    OPENHARNESS_LIVE_DOCKER=1 pytest tests/test_layer11_live.py -s -v
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import docker
import httpx
import pytest
import yaml
from docker.errors import DockerException, ImageNotFound, NotFound

from app.llm_proxy import LLM_TOKEN_ENV, LLM_TOKEN_PREFIX, UNMETERED_CLIENT_STATUS
from app.proxy.handshake import extract_dsh_auth_cookie
from app.runtime.base import MANAGED_BY, USER_LABEL, container_name, volume_name
from app.runtime.token_extractor import extract_launch_token
from tests.test_docker_backend_live import IMAGE as DSH_IMAGE
from tests.test_docker_backend_live import _is_ours
from tests.test_layer9_live import _StubLlm, probes

pytestmark = pytest.mark.skipif(
    not os.environ.get("OPENHARNESS_LIVE_DOCKER"),
    reason="starts real containers; set OPENHARNESS_LIVE_DOCKER=1 to run",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_DIR = REPO_ROOT / "gateway"
GATEWAY_IMAGE = "openharness-gateway:dev"
LABEL = "openharness-l11live"
NETWORK_EDGE, NETWORK_CTL, NETWORK_OPEN = "l11live-edge", "l11live-ctl", "l11live-open"
USER_PREFIX = "l11live-"
ADMIN = ("l11live-admin", "L11live-admin-password-0001")
USER_PASSWORD = "L11live-user-password-0001"
GATEWAY_SECRET = "l11live-unit-test-secret-0123456789abcdef"
REAL_SUBKEY = "sk-l11live-real-secret"

PROXY_ENV = {
    "CONTAINERS": "1",
    "POST": "1",
    "ALLOW_START": "1",
    "ALLOW_STOP": "1",
    "ALLOW_RESTARTS": "1",
    "VOLUMES": "1",
    "IMAGES": "1",
    "NETWORKS": "1",
    "INFO": "1",
    "PING": "1",
    "EXEC": "0",
}
LABELS = {"managed-by": LABEL}

_RELAY = """
import asyncio, sys

async def pipe(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass

async def handle(client_reader, client_writer):
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(sys.argv[1], int(sys.argv[2]))
    except Exception:
        client_writer.close()
        return
    await asyncio.gather(pipe(client_reader, upstream_writer), pipe(upstream_reader, client_writer))

async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", int(sys.argv[3]))
    print("relay listening", flush=True)
    async with server:
        await server.serve_forever()

asyncio.run(main())
"""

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


class _InspectableStubLlm(_StubLlm):
    """Extends ``_StubLlm`` to capture the exact Authorization header sent upstream."""

    def record(self, path: str, headers: Any, body: Any) -> dict:
        rec = super().record(path, headers, body)
        rec["authorization"] = headers.get("Authorization") or headers.get("authorization") or ""
        return rec


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _pinned(name: str) -> str:
    for line in (REPO_ROOT / "docker" / "dsh" / "versions.env").read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == name:
            return value.strip()
    raise AssertionError(f"{name} is not pinned in docker/dsh/versions.env")


def _await_http(url: str, timeout: float, detail: Any = None) -> None:
    deadline = time.monotonic() + timeout
    last = ""
    with httpx.Client(trust_env=False, timeout=5.0) as http:
        while time.monotonic() < deadline:
            try:
                if http.get(url).status_code == 200:
                    return
            except httpx.HTTPError as exc:
                last = exc.__class__.__name__
            time.sleep(0.3)
    shown = detail() if callable(detail) else (detail or "")
    raise AssertionError(f"{url} did not answer 200 within {timeout:.0f}s ({last})\n{shown}")


@dataclass
class Stack:
    client: docker.DockerClient
    workdir: Path
    data: Path
    port: int
    gateway: Any
    llm: _InspectableStubLlm

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _drop_volume(client: docker.DockerClient, user_id: str) -> None:
    try:
        volume = client.volumes.get(volume_name(user_id))
    except NotFound:
        return
    if (volume.attrs.get("Labels") or {}).get("managed-by") == MANAGED_BY:
        volume.remove(force=True)


def _cleanup(client: docker.DockerClient) -> None:
    for container in client.containers.list(all=True, filters={"label": f"managed-by={LABEL}"}):
        container.remove(force=True, v=True)
    for container in client.containers.list(all=True, filters={"name": f"dsh-user-{USER_PREFIX}"}):
        user_id = (container.labels or {}).get(USER_LABEL) or ""
        try:
            if _is_ours(container, user_id):
                container.remove(force=True, v=True)
        except NotFound:
            pass
        _drop_volume(client, user_id)
    for name in (NETWORK_EDGE, NETWORK_CTL, NETWORK_OPEN):
        try:
            client.networks.get(name).remove()
        except NotFound:
            pass


_PROXY_PING = (
    "import sys, urllib.request\n"
    "sys.exit(0 if urllib.request.urlopen('http://l11live-proxy:2375/_ping', timeout=3).status == 200 else 1)\n"
)


def _await_proxy(client: docker.DockerClient) -> None:
    deadline = time.monotonic() + 60
    while True:
        prober = client.containers.run(
            GATEWAY_IMAGE, ["python", "-c", _PROXY_PING], network=NETWORK_CTL, labels=LABELS, detach=True
        )
        try:
            if prober.wait(timeout=30).get("StatusCode") == 0:
                return
        finally:
            prober.remove(force=True, v=True)
        assert time.monotonic() < deadline, "docker-socket-proxy did not answer /_ping"
        time.sleep(0.5)


def _bring_up(client: docker.DockerClient, workdir: Path) -> Stack:
    data = workdir / "data"
    shutil_target = data / "presets" / "default"
    shutil_target.parent.mkdir(parents=True, exist_ok=True)
    import shutil

    shutil.copytree(REPO_ROOT / "data" / "presets" / "default", shutil_target)
    llm = _InspectableStubLlm("127.0.0.1")
    llm.start()
    preset_path = shutil_target / "preset.yaml"
    preset = yaml.safe_load(preset_path.read_text(encoding="utf-8"))
    preset["llm"]["base_url"] = f"http://host.docker.internal:{llm.port}/v1"
    preset_path.write_text(yaml.safe_dump(preset, sort_keys=False, allow_unicode=True), encoding="utf-8")

    for name, internal in ((NETWORK_EDGE, False), (NETWORK_CTL, True), (NETWORK_OPEN, False)):
        client.networks.create(name, driver="bridge", internal=internal, labels=LABELS)
    client.containers.run(
        _pinned("DOCKER_SOCKET_PROXY_IMAGE"),
        name="l11live-proxy",
        detach=True,
        network=NETWORK_CTL,
        labels=LABELS,
        environment=PROXY_ENV,
        volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "ro"}},
    )
    _await_proxy(client)

    port = _free_port()
    gateway = client.containers.create(
        GATEWAY_IMAGE,
        [
            "uvicorn",
            "app.main:create_app",
            "--factory",
            "--host",
            "0.0.0.0",
            "--port",
            "8080",
            "--workers",
            "1",
            "--loop",
            "uvloop",
            "--no-access-log",
            "--timeout-graceful-shutdown",
            "15",
        ],
        name="l11live-gateway",
        labels=LABELS,
        working_dir="/src",
        stop_signal="SIGTERM",
        environment={
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": "/src",
            "DATA_DIR": "/data",
            "HOST_DATA_DIR": str(data),
            "RUNTIME_NETWORK_MODE": "docker_network",
            "DOCKER_NETWORK": NETWORK_OPEN,
            "DOCKER_HOST": "tcp://l11live-proxy:2375",
            "PUBLIC_ORIGIN": "https://portal.local:8443",
            "CONTAINER_START_TIMEOUT_SECONDS": "120",
            "GATEWAY_SECRET": GATEWAY_SECRET,
            "INTERNAL_GATEWAY_URL": "http://gateway:8080",
            "LLM_PROXY_ENABLED": "true",
            "OPENHARNESS_LLM_SUBKEY": REAL_SUBKEY,
            "COOKIE_SECURE": "false",
            "ALLOW_INSECURE_COOKIES": "true",
            "BOOTSTRAP_ADMIN_USERNAME": ADMIN[0],
            "BOOTSTRAP_ADMIN_PASSWORD": ADMIN[1],
        },
        ports={"8080/tcp": ("127.0.0.1", port)},
        volumes={
            str(GATEWAY_DIR): {"bind": "/src", "mode": "ro"},
            str(data): {"bind": "/data", "mode": "rw"},
        },
    )
    client.networks.get(NETWORK_EDGE).connect(gateway, aliases=["gateway"])
    client.networks.get(NETWORK_OPEN).connect(gateway, aliases=["gateway"])
    client.networks.get(NETWORK_CTL).connect(gateway)
    gateway.start()
    _await_http(
        f"http://127.0.0.1:{port}/healthz",
        timeout=120,
        detail=lambda: gateway.logs().decode("utf-8", errors="replace")[-2500:],
    )
    return Stack(
        client=client,
        workdir=workdir,
        data=data,
        port=port,
        gateway=gateway,
        llm=llm,
    )


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    client = docker.from_env(timeout=30)
    try:
        client.ping()
    except DockerException as exc:
        pytest.skip(f"Docker engine unreachable: {exc}")
    for image in (DSH_IMAGE, GATEWAY_IMAGE, _pinned("DOCKER_SOCKET_PROXY_IMAGE")):
        try:
            client.images.get(image)
        except ImageNotFound:
            pytest.skip(f"{image} is not present locally")
    workdir = tmp_path_factory.mktemp("l11-live")
    _cleanup(client)
    brought_up = _bring_up(client, workdir)
    try:
        yield brought_up
    finally:
        brought_up.llm.stop()
        _cleanup(client)
        client.close()


class _Dsh:
    def __init__(self, handshake: Any) -> None:
        self.hs = handshake
        self.session_id = probes.create_session(self, handshake)

    def rpc(self, handshake: Any, method: str, args: dict, timeout: float = 60.0) -> Any:
        return probes.dsh_rpc(handshake, method, args, timeout=timeout)

    async def turn(self, marker: str) -> dict:
        return await asyncio.to_thread(probes.run_turn, self, self.hs, self.session_id, marker)


class House:
    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.users: list[str] = []
        self.relays: list[Any] = []

    def container(self, username: str) -> Any:
        return self.stack.client.containers.get(container_name(username))

    @asynccontextmanager
    async def session(
        self, username: str, *, base: str | None = None, verify: Any = True, password: str = USER_PASSWORD
    ) -> AsyncIterator[httpx.AsyncClient]:
        base = base or self.stack.base
        async with httpx.AsyncClient(base_url=base, verify=verify, trust_env=False, timeout=240.0) as client:
            login = await client.post(
                "/login", json={"username": username, "password": password}, headers={"Origin": base}
            )
            assert login.status_code == 200, login.text
            client.headers["Origin"] = base
            yield client

    async def add_user(self, username: str) -> None:
        async with self.session(ADMIN[0], password=ADMIN[1]) as admin:
            created = await admin.post(
                "/api/admin/users",
                json={"username": username, "password": USER_PASSWORD, "role": "default", "is_admin": False},
            )
            assert created.status_code == 201, created.text
        self.users.append(username)

    async def launch(self, client: httpx.AsyncClient, username: str) -> float:
        started = time.monotonic()
        launched = await client.post("/api/me/container/launch")
        took = time.monotonic() - started
        assert launched.status_code == 200 and launched.json().get("ready") is True, launched.text
        return took

    def forward(self, username: str) -> int:
        port = _free_port()
        relay = self.stack.client.containers.run(
            GATEWAY_IMAGE,
            ["python", "-c", _RELAY, container_name(username), "3080", "3080"],
            name=f"l11live-relay-{username.removeprefix(USER_PREFIX)}",
            detach=True,
            network=NETWORK_OPEN,
            labels=LABELS,
            ports={"3080/tcp": ("127.0.0.1", port)},
        )
        self.relays.append(relay)
        deadline = time.monotonic() + 60
        while b"relay listening" not in relay.logs():
            assert time.monotonic() < deadline, relay.logs().decode("utf-8", errors="replace")
            time.sleep(0.2)
        return port

    def dsh(self, username: str) -> _Dsh:
        port = self.forward(username)
        container = self.container(username)
        authority = f"{container_name(username)}:3080"
        deadline = time.monotonic() + 60
        with httpx.Client(trust_env=False, timeout=10.0) as http:
            while time.monotonic() < deadline:
                token = extract_launch_token(container.logs().decode("utf-8", errors="replace"))
                if token is not None:
                    try:
                        response = http.get(
                            f"http://127.0.0.1:{port}/",
                            params={"token": token},
                            headers={
                                "Host": authority,
                                "X-Forwarded-Host": authority,
                                "X-Forwarded-Proto": "http",
                            },
                        )
                    except httpx.TransportError:
                        pass
                    else:
                        cookie = extract_dsh_auth_cookie(response.headers.get_list("set-cookie"))
                        if cookie:
                            handshake = probes.Handshake(port, token, cookie)
                            handshake.authority = authority
                            return _Dsh(handshake)
                time.sleep(0.5)
        raise AssertionError("DSH handshake failed")

    def cleanup(self) -> None:
        for relay in self.relays:
            relay.remove(force=True, v=True)
        for username in self.users:
            try:
                container = self.container(username)
            except NotFound:
                pass
            else:
                if _is_ours(container, username):
                    container.remove(force=True, v=True)
            _drop_volume(self.stack.client, username)


@pytest.fixture
def house(stack: Stack) -> Iterator[House]:
    brought = House(stack)
    try:
        yield brought
    finally:
        brought.cleanup()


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
        await asyncio.to_thread(
            _await_http,
            f"{stack.base}/healthz",
            120,
            lambda: stack.gateway.logs().decode("utf-8", errors="replace")[-2500:],
        )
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
        own_ip = mine.attrs["NetworkSettings"]["Networks"][NETWORK_OPEN]["IPAddress"]
        endpoint = "http://gateway:8080/internal/llm/v1/chat/completions"

        # Cross-container spoofing rejected
        assert _llm_from(theirs, endpoint, own_token)["status"] == 403
        assert _llm_from(theirs, endpoint, own_token, xff=own_ip)["status"] == 403
        assert _llm_from(mine, endpoint, f"{LLM_TOKEN_PREFIX}user.{own}.default.{'0'*16}.{'0'*64}")["status"] == 401

    # Nginx blocks /internal/llm/... from outside
    try:
        stack.client.images.get(_pinned("NGINX_IMAGE"))
    except ImageNotFound:
        return
    certs = tmp_path / "certs"
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, str(REPO_ROOT / "scripts" / "gen_self_signed_cert.py"), "--out-dir", str(certs)],
        check=True,
    )
    https_port = _free_port()
    stack.client.containers.run(
        _pinned("NGINX_IMAGE"),
        name="l11live-nginx",
        detach=True,
        network=NETWORK_EDGE,
        labels=LABELS,
        ports={"443/tcp": ("127.0.0.1", https_port)},
        volumes={
            str((REPO_ROOT / "deploy" / "nginx" / "dsh-portal.conf").resolve()): {
                "bind": "/etc/nginx/conf.d/default.conf",
                "mode": "ro",
            },
            str(certs.resolve()): {"bind": "/etc/nginx/certs", "mode": "ro"},
        },
    )
    context = ssl.create_default_context(cafile=str(certs / "portal.crt"))
    async with httpx.AsyncClient(
        base_url=f"https://127.0.0.1:{https_port}", verify=context, trust_env=False, timeout=30.0
    ) as outsider:
        deadline = time.monotonic() + 30
        while True:
            try:
                if (await outsider.get("/healthz")).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert time.monotonic() < deadline
            await asyncio.sleep(0.2)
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
        await asyncio.to_thread(
            _await_http,
            f"{stack.base}/healthz",
            120,
            lambda: stack.gateway.logs().decode("utf-8", errors="replace")[-2500:],
        )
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
