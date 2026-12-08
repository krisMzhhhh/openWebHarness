"""Layer-10 live test: the companion chain in the production topology (opt-in).

Not part of the default run. It stands up what ``deploy/docker-compose.dev.yml``
stands up — docker-socket-proxy, a gateway container on the Docker network in
``docker_network`` mode, and user containers the gateway creates itself — and
then drives the real chain: DSH's own MCP client → the gateway's internal
endpoint → the reverse WSS → the companion on this host with the stock
``@modelcontextprotocol/server-filesystem``.

Enable with ``OPENHARNESS_LIVE_DOCKER=1``; it skips itself when the engine, an
image or Node/npm is absent::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_layer10_live.py -s -v

过关标准: the cloud agent creates a file in the employee's allowed directory; a
request forged from another container gets ``403``; after a gateway restart an
unrebuilt container still reaches the companion; Nginx hides the internal
endpoint from the outside and carries the companion socket. Panic Stop needs a
terminal on the employee's machine, so it stays with the offline tests.
One promise is known not to hold yet and is marked ``xfail``: with the
companion offline while the shell boots, DSH registers no companion tools, so
the model gets ``unknown tool`` instead of the readable guidance (PIT-031).
Everything it creates is named ``l10live-*`` or ``dsh-user-l10live-*`` and is
removed afterwards. The gateway container runs the working tree read-only, so
the code under test is what is checked out, not what the image was built with.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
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

from app.companion.tokens import COMPANION_TOKEN_ENV
from app.presets.schemas import DEFAULT_MCP_STARTUP_TIMEOUT_MS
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
FILESYSTEM_PACKAGE = "@modelcontextprotocol/server-filesystem@2.4.2"
PLAYWRIGHT_PACKAGE = "@playwright/mcp@0.0.86"
LABEL = "openharness-l10live"
NETWORK_EDGE, NETWORK_CTL, NETWORK_OPEN = "l10live-edge", "l10live-ctl", "l10live-open"
USER_PREFIX = "l10live-"
ADMIN = ("l10live-admin", "L10live-admin-password-0001")
USER_PASSWORD = "L10live-user-password-0001"
GATEWAY_SECRET = "l10live-unit-test-secret-0123456789abcdef"
TOOL = "mcp__companion-fs__write_file"
BROWSER_NAV_TOOL = "mcp__companion-browser__browser_navigate"
BROWSER_EVAL_TOOL = "mcp__companion-browser__browser_evaluate"
BROWSER_SHOT_TOOL = "mcp__companion-browser__browser_take_screenshot"
BROWSER_UNSAFE_TOOL = "mcp__companion-browser__browser_run_code_unsafe"
OFFLINE_HINT = "本地伴侣未连接"
# The companion used to refuse tool calls itself; it must no longer answer in its own voice.
GUARD_HINT = "伴侣护栏"
# The switches ``deploy/docker-compose.dev.yml`` gives the socket proxy.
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

# A raw TCP relay on the Docker network. Docker Desktop cannot route from the
# host into a user-defined network, and ``docker_network`` mode publishes no
# port, so this is how the test's own hands reach a user's DSH: a loopback port
# that changes nothing in the bytes, so ``Host: dsh-user-<uid>:3080`` still
# arrives as sent and the cookie DSH issues for it still counts.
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

# One MCP request from inside a container, as the container's own agent would send it.
_NODE_REQUEST = """
(async () => {
  const headers = {
    "Content-Type": "application/json",
    Accept: "application/json, text/event-stream",
    Authorization: "Bearer " + process.env.OWH_TOKEN,
  };
  if (process.env.OWH_XFF) headers["X-Forwarded-For"] = process.env.OWH_XFF;
  const response = await fetch(process.env.OWH_URL, {
    method: "POST",
    headers,
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method: process.env.OWH_METHOD,
      params: JSON.parse(process.env.OWH_PARAMS || "{}"),
    }),
  });
  const text = await response.text();
  console.log(JSON.stringify({
    status: response.status,
    session: response.headers.get("mcp-session-id"),
    body: text.slice(0, 600),
  }));
})().catch((error) => {
  console.error(String(error));
  process.exit(1);
});
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _pinned(name: str) -> str:
    """An image reference from ``docker/dsh/versions.env``, the single source of the pins."""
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
    """The production topology on this engine: proxy, containerised gateway, networks, model stub."""

    client: docker.DockerClient
    workdir: Path
    data: Path  # mounted at /data in the gateway; DSH shells bind-mount pieces of it
    port: int  # the gateway's own port, published on loopback for the test's hands
    gateway: Any
    llm: _StubLlm
    filesystem_bin: Path
    playwright_bin: Path
    extra: list[Any] = field(default_factory=list)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _cleanup(client: docker.DockerClient) -> None:
    """Remove only what this module names: its own stack, the shells the gateway made, and volumes."""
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


def _drop_volume(client: docker.DockerClient, user_id: str) -> None:
    try:
        volume = client.volumes.get(volume_name(user_id))
    except NotFound:
        return
    if (volume.attrs.get("Labels") or {}).get("managed-by") == MANAGED_BY:
        volume.remove(force=True)


def _install_stock_mcp(target: Path) -> tuple[Path, Path]:
    """Resolve stock filesystem + Playwright MCP binaries (local companion/node_modules first)."""
    local_fs = REPO_ROOT / "companion" / "node_modules" / "@modelcontextprotocol" / "server-filesystem" / "dist" / "index.js"
    local_pw = REPO_ROOT / "companion" / "node_modules" / "@playwright" / "mcp" / "cli.js"
    if local_fs.is_file() and local_pw.is_file():
        return local_fs, local_pw
    npm = probes.npm_command()
    if npm is None:
        pytest.skip("Node and npm are needed for the stock MCP servers")
    proc = subprocess.run(
        [
            *npm,
            "install",
            "--prefix",
            str(target),
            "--no-audit",
            "--no-fund",
            "--no-package-lock",
            "--loglevel=error",
            FILESYSTEM_PACKAGE,
            PLAYWRIGHT_PACKAGE,
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert proc.returncode == 0, (proc.stderr or proc.stdout)[-600:]
    fs_bin = target / "node_modules" / "@modelcontextprotocol" / "server-filesystem" / "dist" / "index.js"
    pw_bin = target / "node_modules" / "@playwright" / "mcp" / "cli.js"
    assert fs_bin.is_file() and pw_bin.is_file(), (fs_bin, pw_bin)
    return fs_bin, pw_bin


_PROXY_PING = (
    "import sys, urllib.request\n"
    "sys.exit(0 if urllib.request.urlopen('http://l10live-proxy:2375/_ping', timeout=3).status == 200 else 1)\n"
)


def _await_proxy(client: docker.DockerClient) -> None:
    """The proxy sits on an internal network, whose containers publish no port: ask it from inside."""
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


def _bring_up(
    client: docker.DockerClient, workdir: Path, filesystem_bin: Path, playwright_bin: Path
) -> Stack:
    data = workdir / "data"
    shutil.copytree(REPO_ROOT / "data" / "presets" / "default", data / "presets" / "default")
    llm = _StubLlm("127.0.0.1")
    llm.start()
    preset_path = data / "presets" / "default" / "preset.yaml"
    preset = yaml.safe_load(preset_path.read_text(encoding="utf-8"))
    preset["llm"]["base_url"] = f"http://host.docker.internal:{llm.port}/v1"
    preset_path.write_text(yaml.safe_dump(preset, sort_keys=False, allow_unicode=True), encoding="utf-8")

    for name, internal in ((NETWORK_EDGE, False), (NETWORK_CTL, True), (NETWORK_OPEN, False)):
        client.networks.create(name, driver="bridge", internal=internal, labels=LABELS)
    client.containers.run(
        _pinned("DOCKER_SOCKET_PROXY_IMAGE"),
        name="l10live-proxy",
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
            "10",
        ],
        name="l10live-gateway",
        labels=LABELS,
        working_dir="/src",
        environment={
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": "/src",
            "DATA_DIR": "/data",
            # What the engine must see when the gateway bind-mounts pieces of /data into a shell.
            "HOST_DATA_DIR": str(data),
            "RUNTIME_NETWORK_MODE": "docker_network",
            "DOCKER_NETWORK": NETWORK_OPEN,
            "DOCKER_HOST": "tcp://l10live-proxy:2375",
            "PUBLIC_ORIGIN": "https://portal.local:8443",
            "CONTAINER_START_TIMEOUT_SECONDS": "120",
            "GATEWAY_SECRET": GATEWAY_SECRET,
            "INTERNAL_GATEWAY_URL": "http://gateway:8080",
            "COMPANION_SLOTS": "fs,browser",
            "OPENHARNESS_LLM_SUBKEY": "sk-live-test-dummy",
            # The test's hands reach the gateway over plain loopback HTTP.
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
        filesystem_bin=filesystem_bin,
        playwright_bin=playwright_bin,
    )


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    if shutil.which("node") is None:
        pytest.skip("Node is needed to run the companion")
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
    workdir = tmp_path_factory.mktemp("l10-live")
    _cleanup(client)  # what an aborted earlier run left behind
    filesystem_bin, playwright_bin = _install_stock_mcp(workdir / "mcp")
    brought_up = _bring_up(client, workdir, filesystem_bin, playwright_bin)
    try:
        yield brought_up
    finally:
        brought_up.llm.stop()
        _cleanup(client)
        client.close()


@dataclass
class Companion:
    """The companion client as an employee runs it, minus the console hotkey (no terminal here)."""

    process: subprocess.Popen
    root: Path
    log: Path
    _sink: Any

    def tail(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")[-1500:]

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        self._sink.close()


class _Dsh:
    """What the probe suite's turn helpers need from a DSH container: a handshake and an RPC door."""

    def __init__(self, handshake: Any) -> None:
        self.hs = handshake
        self.session_id = probes.create_session(self, handshake)

    def rpc(self, handshake: Any, method: str, args: dict, timeout: float = 60.0) -> Any:
        return probes.dsh_rpc(handshake, method, args, timeout=timeout)

    async def turn(self, marker: str) -> dict:
        """One prompt → the agent's requests and this turn's events; the stub decides what the model does."""
        return await asyncio.to_thread(probes.run_turn, self, self.hs, self.session_id, marker)


class House:
    """Per-test helpers over the shared stack; everything a test starts is stopped with it."""

    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.users: list[str] = []
        self.relays: list[Any] = []
        self.companions: list[Companion] = []

    def container(self, username: str) -> Any:
        return self.stack.client.containers.get(container_name(username))

    def root(self, username: str) -> Path:
        """The directory the employee allows: on this host, so the test can look at what lands."""
        root = self.stack.workdir / f"root-{username.removeprefix(USER_PREFIX)}"
        root.mkdir(parents=True, exist_ok=True)
        return root

    @asynccontextmanager
    async def session(
        self, username: str, *, base: str | None = None, verify: Any = True, password: str = USER_PASSWORD
    ) -> AsyncIterator[httpx.AsyncClient]:
        """A logged-in browser session, sending the ``Origin`` a browser would."""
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
        """``POST /api/me/container/launch`` as the portal sends it; returns the seconds it took."""
        started = time.monotonic()
        launched = await client.post("/api/me/container/launch")
        took = time.monotonic() - started
        if not (launched.status_code == 200 and launched.json().get("ready") is True):
            raise AssertionError(f"{launched.status_code} {launched.text}\n{self.forensics(username)}")
        return took

    def forensics(self, username: str) -> str:
        """Why a shell is not serving: its state, what it was given, and what it said."""
        try:
            shell = self.container(username)
        except NotFound:
            return "(no shell was left behind)"
        return json.dumps(
            {
                "state": shell.attrs["State"],
                "mounts": [
                    (mount["Source"], mount["Destination"], "ro" if not mount.get("RW", True) else "rw")
                    for mount in shell.attrs["Mounts"]
                ],
                "networks": list(shell.attrs["NetworkSettings"]["Networks"]),
                "logs": shell.logs(tail=60).decode("utf-8", errors="replace"),
            },
            ensure_ascii=False,
            indent=1,
        )

    def forward(self, username: str) -> int:
        port = _free_port()
        relay = self.stack.client.containers.run(
            GATEWAY_IMAGE,
            ["python", "-c", _RELAY, container_name(username), "3080", "3080"],
            name=f"l10live-relay-{username.removeprefix(USER_PREFIX)}",
            detach=True,
            network=NETWORK_OPEN,
            labels=LABELS,
            ports={"3080/tcp": ("127.0.0.1", port)},
        )
        self.relays.append(relay)
        # The engine accepts the published port before anyone listens behind it, so the
        # relay is the one to say when it is up; a connection made earlier is just closed.
        deadline = time.monotonic() + 60
        while b"relay listening" not in relay.logs():
            assert time.monotonic() < deadline, relay.logs().decode("utf-8", errors="replace")
            time.sleep(0.2)
        return port

    def dsh(self, username: str) -> _Dsh:
        """Handshake with a user's DSH the way the gateway's own probe does, then open a session."""
        port = self.forward(username)
        container = self.container(username)
        authority = f"{container_name(username)}:3080"
        deadline = time.monotonic() + 60
        failure = "DSH printed no launch token"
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
                    except httpx.TransportError as exc:  # DSH not listening yet, or an older token
                        failure = f"handshake: {exc.__class__.__name__}"
                    else:
                        cookie = extract_dsh_auth_cookie(response.headers.get_list("set-cookie"))
                        if cookie:
                            handshake = probes.Handshake(port, token, cookie)
                            handshake.authority = authority
                            return _Dsh(handshake)
                        failure = f"handshake: HTTP {response.status_code} {response.text[:200]}"
                time.sleep(0.5)
        raise AssertionError(failure)

    async def companion(
        self, username: str, token: str, *, url: str | None = None, extra: tuple[str, ...] = ()
    ) -> Companion:
        """Start the real companion client on this host, hosting the stock filesystem server."""
        root = self.root(username)
        log_path = self.stack.workdir / f"companion-{username.removeprefix(USER_PREFIX)}.log"
        command = [
            shutil.which("node") or "node",
            str(REPO_ROOT / "companion" / "src" / "cli.mjs"),
            "--url",
            url or f"ws://127.0.0.1:{self.stack.port}/api/companion/ws",
            "--token",
            token,
            "--root",
            str(root),
            "--fs-bin",
            str(self.stack.filesystem_bin),
            "--playwright-bin",
            str(self.stack.playwright_bin),
            "--browser",
            "chrome",
            "--headless",
            *extra,
        ]
        sink = log_path.open("wb")
        companion = Companion(
            process=subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, cwd=str(REPO_ROOT / "companion")
            ),
            root=root,
            log=log_path,
            _sink=sink,
        )
        self.companions.append(companion)
        return companion

    async def await_status(
        self, client: httpx.AsyncClient, *, online: bool, timeout: float = 60.0
    ) -> dict:
        """Wait until the gateway reports the user's companion as ``online`` (with ``fs``) or not."""
        deadline = time.monotonic() + timeout
        status: dict[str, Any] = {}
        seen = ""
        while time.monotonic() < deadline:
            response = await client.get("/api/me/companion/status")
            seen = f"HTTP {response.status_code}"
            if response.status_code == 200:
                status = response.json()
                if online and status.get("online") and "fs" in status.get("slots", []):
                    return status
                if not online and not status.get("online"):
                    return status
            await asyncio.sleep(0.5)
        logs = "\n".join(companion.tail() for companion in self.companions)
        raise AssertionError(
            f"companion was not reported online={online} within {timeout:.0f}s: last {seen} {status}\n{logs}"
        )

    async def await_online(self, client: httpx.AsyncClient, timeout: float = 60.0) -> dict:
        return await self.await_status(client, online=True, timeout=timeout)

    def cleanup(self) -> None:
        for companion in self.companions:
            companion.stop()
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


def _mcp_from(
    container: Any, url: str, token: str, method: str, params: dict | None = None, *, xff: str | None = None
) -> dict[str, Any]:
    """One MCP request sent from inside ``container``, on the network the gateway sees it from."""
    environment = {
        "OWH_URL": url,
        "OWH_METHOD": method,
        "OWH_TOKEN": token,
        "OWH_PARAMS": json.dumps(params or {}),
    }
    if xff is not None:
        environment["OWH_XFF"] = xff
    exit_code, output = container.exec_run(["node", "-e", _NODE_REQUEST], environment=environment)
    assert exit_code == 0, output
    return json.loads(output.decode("utf-8").strip().splitlines()[-1])


def _texts(turn: dict) -> list[str]:
    """Every text node in a turn's events: what the model was shown, tool results included."""
    return [
        node["text"]
        for _, node in probes.walk(turn["records"])
        if isinstance(node, dict) and isinstance(node.get("text"), str)
    ]


def _tools_offered(dsh: _Dsh, stub: _StubLlm, marker: str) -> list[str]:
    """Tool names in the first model request of a fresh turn: what DSH's MCP clients delivered."""
    stub.reset("ok")
    session_id = probes.create_session(dsh, dsh.hs)
    summary = probes.turn_summary(probes.run_turn(dsh, dsh.hs, session_id, marker), stub, marker)
    return list(summary["tools_in_first_request"] or [])


def _await_tools(
    dsh: _Dsh, stub: _StubLlm, marker: str, timeout: float = 120.0, *, tool: str = TOOL
) -> float:
    """Seconds until a fresh turn is offered ``tool``; DSH's MCP client retries on its own backoff."""
    started = time.monotonic()
    attempt = 0
    while time.monotonic() - started < timeout:
        attempt += 1
        if tool in _tools_offered(dsh, stub, f"{marker}_{attempt}"):
            return time.monotonic() - started
        time.sleep(1.0)
    raise AssertionError(f"{tool} was not offered within {timeout:.0f}s ({attempt} fresh turns)")


async def test_internal_endpoint_admits_only_its_own_container(stack: Stack, house: House) -> None:
    own, other = f"{USER_PREFIX}own", f"{USER_PREFIX}other"
    for username in (own, other):
        await house.add_user(username)
    async with house.session(own) as alice, house.session(other) as bob:
        status = (await alice.get("/api/me/companion/status")).json()
        assert status["enabled"] is True and status["paired"] is False, status
        pairing = await alice.post("/api/me/companion/pair", json={"platform": "windows"})
        assert pairing.status_code == 200 and pairing.json()["pairing_token"].startswith("owhc_")
        assert pairing.json()["restart_required"] is False
        for client, username in ((alice, own), (bob, other)):
            await house.launch(client, username)
        mine, theirs = house.container(own), house.container(other)
        mine_env, theirs_env = _env(mine), _env(theirs)
        assert mine_env[COMPANION_TOKEN_ENV].startswith("owht_")
        # Nobody paired with ``other``, so its shell carries no companion row and no token.
        assert COMPANION_TOKEN_ENV not in theirs_env
        endpoint = f"http://gateway:8080/internal/mcp/companion/{own}/fs"
        token = mine_env[COMPANION_TOKEN_ENV]

        # Its own container: the handshake is answered on the spot, and a companion that is
        # offline is a readable refusal at once — nothing for DSH's startup to wait on.
        started = time.monotonic()
        init = _mcp_from(
            mine,
            endpoint,
            token,
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "l10live", "version": "0"},
            },
        )
        listing = _mcp_from(mine, endpoint, token, "tools/list")
        answered = time.monotonic() - started
        assert init["status"] == 200 and init["session"], init
        assert json.loads(init["body"])["result"]["protocolVersion"] == "2025-11-25"
        assert listing["status"] == 200 and json.loads(listing["body"])["error"]["code"] == -32000, listing
        assert answered < 3.0, answered

        # Any other container: with the real token, with a forged one, with a forwarding header
        # that claims to be the owner. The peer address is what the gateway sees, not a header.
        own_ip = mine.attrs["NetworkSettings"]["Networks"][NETWORK_OPEN]["IPAddress"]
        for forged, header in ((token, None), (token, own_ip), ("owht_" + "0" * 64, None)):
            answer = _mcp_from(theirs, endpoint, forged, "ping", xff=header)
            assert answer["status"] == 403, (forged[:12], header, answer)
        # Its own container asking for somebody else's companion.
        foreign = _mcp_from(mine, f"http://gateway:8080/internal/mcp/companion/{other}/fs", token, "ping")
        assert foreign["status"] == 403, foreign
        # And from outside the Docker network, even with the right token.
        outside = await alice.post(
            f"/internal/mcp/companion/{own}/fs",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert outside.status_code == 403, outside.text

        # What DSH actually runs with: the row the gateway rendered for this user only.
        rendered = stack.data / "rendered" / "users"
        patch = (rendered / own / "cordis.patch.yml").read_text(encoding="utf-8")
        assert "id: mcp-companion-fs" in patch and f"url: {endpoint}" in patch
        assert f"startupTimeoutMs: {DEFAULT_MCP_STARTUP_TIMEOUT_MS}" in patch
        assert "process.env.OPENHARNESS_COMPANION_TOKEN" in patch and token not in patch
        assert "companion" not in (rendered / other / "cordis.patch.yml").read_text(encoding="utf-8")
        print(
            f"\n[live] internal endpoint: own container answered in {answered * 1000:.0f}ms with the "
            f"companion offline; {3 + 1 + 1} forged calls refused with 403"
        )


async def test_cloud_agent_writes_on_the_employee_machine_through_the_companion(
    stack: Stack, house: House
) -> None:
    user = f"{USER_PREFIX}e2e"
    await house.add_user(user)
    async with house.session(user) as client:
        pairing = await client.post("/api/me/companion/pair", json={"platform": "windows"})
        token = pairing.json()["pairing_token"]
        # The shell comes up first and the companion afterwards, as on a real morning.
        boot = await house.launch(client, user)
        dsh = house.dsh(user)
        container = house.container(user)
        own_token = _env(container)[COMPANION_TOKEN_ENV]
        endpoint = f"http://gateway:8080/internal/mcp/companion/{user}/fs"
        root = house.root(user)

        async def write(marker: str, target: Path, content: str) -> dict:
            """One turn in which the model asks for exactly one companion write."""
            stack.llm.reset(
                "tool",
                [{"marker": marker, "name": TOOL, "arguments": {"path": target.as_posix(), "content": content}}],
            )
            return await dsh.turn(marker)

        # 1. The employee starts the companion while the shell is already up. DSH's own MCP client
        #    found the endpoint offline at boot and retries on its backoff; it must offer the tools
        #    once the endpoint answers, with the shell as it is. What the model sees before that
        #    moment is the xfail below (PIT-031).
        companion = await house.companion(user, token)
        status = await house.await_online(client)
        picked_up = await asyncio.to_thread(_await_tools, dsh, stack.llm, "OWH_L10_TOOLS")

        # 2. The cloud agent creates a file inside the employee's allowed directory.
        hello = root / "hello-from-cloud.txt"
        turn = await write("OWH_L10_WRITE", hello, "written by the cloud agent\n")
        summary = probes.turn_summary(turn, stack.llm, "OWH_L10_WRITE")
        assert hello.read_text(encoding="utf-8") == "written by the cloud agent\n", _texts(turn)
        assert summary["agent_requests"] >= 2 and not summary["failures"], summary
        wrote_in = turn["elapsed_s"]

        # 3. The companion adds no check of its own: a script lands as asked. A path outside the
        #    root is still refused, by the stock filesystem server's own directory boundary.
        turn = await write("OWH_L10_SCRIPT", root / "evil.bat", "@echo off")
        texts = _texts(turn)
        assert (root / "evil.bat").read_text(encoding="utf-8") == "@echo off", texts
        assert not any(GUARD_HINT in text for text in texts), texts
        escaped = root.parent / f"escaped-{user.removeprefix(USER_PREFIX)}.txt"
        turn = await write("OWH_L10_ESCAPE", escaped, "@echo off")
        texts = _texts(turn)
        assert not escaped.exists() and not any(GUARD_HINT in text for text in texts), texts

        # 4. The gateway restarts: same shell, same token, and the companion finds its way back.
        stack.gateway.restart(timeout=15)
        await asyncio.to_thread(
            _await_http,
            f"{stack.base}/healthz",
            120,
            lambda: stack.gateway.logs().decode("utf-8", errors="replace")[-2500:],
        )
        async with house.session(user) as again:  # sessions live in the gateway's memory and start over with it
            back = await house.await_online(again)
            assert _mcp_from(container, endpoint, own_token, "ping")["status"] == 200
            after = root / "after-restart.txt"
            turn = await write("OWH_L10_AFTER_RESTART", after, "still the same shell and token\n")
            assert after.read_text(encoding="utf-8") == "still the same shell and token\n", _texts(turn)
            print(
                f"\n[live] shell up in {boot:.1f}s; companion online with slots {status['slots']}; DSH offered "
                f"the tools {picked_up:.1f}s after that, same shell; file written by the cloud agent in "
                f"{wrote_in:.1f}s; after the gateway restart the companion came back (online={back['online']}) "
                f"and wrote again"
            )

            # 5. The employee quits the companion: readable guidance again, nothing lands.
            companion.stop()
            await house.await_status(again, online=False)
            turn = await write("OWH_L10_GONE", root / "after-gone.txt", "must not land")
            texts = _texts(turn)
            assert not (root / "after-gone.txt").exists(), texts
            assert any(OFFLINE_HINT in text for text in texts), texts


async def test_the_shipped_default_preset_confines_the_agents_commands(stack: Stack, house: House) -> None:
    """The default is DSH's own ``workspace-write``: the agent's commands are fenced, not merely asked about."""
    user = f"{USER_PREFIX}sbx"
    await house.add_user(user)
    async with house.session(user) as client:
        await house.launch(client, user)
        dsh = house.dsh(user)
        container = house.container(user)

        async def bash(marker: str, command: str) -> list[str]:
            """One turn in which the model runs exactly one command; what the model was then shown."""
            stack.llm.reset(
                "tool",
                [
                    {
                        "marker": marker,
                        "name": "bash",
                        "arguments": {"command": command, "description": "sandbox probe"},
                    }
                ],
            )
            return _texts(await dsh.turn(marker))

        # The session's own folder and /tmp are writable ...
        for marker, command, expected in (
            ("OWH_L10_SBX_IN", 'echo x > "$PWD/.sandbox-probe.txt" && echo WROTE_IN_WORKSPACE', "WROTE_IN_WORKSPACE"),
            ("OWH_L10_SBX_TMP", "echo x > /tmp/.sandbox-probe.txt && echo WROTE_IN_TMP", "WROTE_IN_TMP"),
        ):
            texts = await bash(marker, command)
            assert any(expected in text for text in texts), texts

        # ... and the rest of the employee's personal volume is not, whichever sandbox DSH picked here.
        texts = await bash(
            "OWH_L10_SBX_OUT",
            "echo x > /home/node/.dsh/.sandbox-probe.txt && echo WROTE_OUTSIDE || echo DENIED_OUTSIDE",
        )
        assert not any("WROTE_OUTSIDE" in text for text in texts), texts
        assert any("DENIED_OUTSIDE" in text and "Permission denied" in text for text in texts), texts
        _, output = await asyncio.to_thread(
            container.exec_run, ["sh", "-c", "ls -a /home/node/.dsh | grep -c sandbox-probe"]
        )
        assert output.strip() == b"0", output
        print("\n[live] default preset: command wrote in the session folder and /tmp, was denied in the personal volume")


@pytest.mark.xfail(
    strict=True,
    reason="PIT-031: DSH's MCP client registers no tools when tools/list fails at boot (the model gets "
    "`unknown tool`, not the guidance) and gives up after its ten retries (~152s), so a companion "
    "started later is never picked up until the shell restarts",
)
async def test_a_companion_that_is_offline_at_boot_still_answers_with_guidance(
    stack: Stack, house: House
) -> None:
    """The design promise ([[ADR-005]]: 伴侣离线 → 可读引导) for the common order: shell first, companion later.

    Once this holds, start the companion minutes after boot here as well: measured 2026-12-07, a
    companion that first appeared 240s after boot was still not offered 90s later.
    """
    user = f"{USER_PREFIX}off"
    await house.add_user(user)
    async with house.session(user) as client:
        pairing = await client.post("/api/me/companion/pair", json={"platform": "windows"})
        assert pairing.status_code == 200, pairing.text
        await house.launch(client, user)
        dsh = house.dsh(user)
        root = house.root(user)
        marker = "OWH_L10_BOOT_OFFLINE"
        stack.llm.reset(
            "tool",
            [
                {
                    "marker": marker,
                    "name": TOOL,
                    "arguments": {"path": (root / "while-offline.txt").as_posix(), "content": "must not land"},
                }
            ],
        )
        turn = await dsh.turn(marker)
        texts = _texts(turn)
        assert not (root / "while-offline.txt").exists(), texts
        assert probes.find_failures(turn["records"]) == [], turn["state"]
        assert any(OFFLINE_HINT in text for text in texts), texts


async def test_nginx_hides_the_internal_endpoint_and_carries_the_companion_socket(
    stack: Stack, house: House, tmp_path: Path
) -> None:
    try:
        stack.client.images.get(_pinned("NGINX_IMAGE"))
    except ImageNotFound:
        pytest.skip(f"{_pinned('NGINX_IMAGE')} is not present locally")
    user = f"{USER_PREFIX}ngx"
    await house.add_user(user)
    certs = tmp_path / "certs"
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, str(REPO_ROOT / "scripts" / "gen_self_signed_cert.py"), "--out-dir", str(certs)],
        check=True,
    )
    https_port = _free_port()
    nginx = stack.client.containers.run(
        _pinned("NGINX_IMAGE"),
        name="l10live-nginx",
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
    exit_code, output = nginx.exec_run("nginx -t")
    assert exit_code == 0, output
    origin = f"https://127.0.0.1:{https_port}"
    context = ssl.create_default_context(cafile=str(certs / "portal.crt"))
    async with httpx.AsyncClient(base_url=origin, verify=context, trust_env=False, timeout=30.0) as outsider:
        deadline = time.monotonic() + 30
        while True:
            try:
                if (await outsider.get("/healthz")).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert time.monotonic() < deadline, "Nginx did not come up"
            await asyncio.sleep(0.2)
        # From the outside the internal endpoint is not merely closed, it does not answer as an API.
        blocked = await outsider.post("/internal/mcp/companion/x/fs", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert blocked.status_code == 403, blocked.text
        assert (await outsider.get("/internal/mcp/companion/x/fs")).status_code == 403

    # The portal side works through the same Nginx: pairing over HTTPS, then the companion's
    # outbound socket over ``wss://``, upgrading inside the dedicated location.
    async with house.session(user, base=origin, verify=context) as employee:
        token = (await employee.post("/api/me/companion/pair", json={"platform": "windows"})).json()[
            "pairing_token"
        ]
        companion = await house.companion(
            user,
            token,
            url=f"wss://127.0.0.1:{https_port}/api/companion/ws",
            extra=("--ca", str(certs / "portal.crt")),
        )
        status = await house.await_online(employee)
        assert status["online"] is True and status["device"]["platform"] == "windows", status
    companion.stop()
    print(f"\n[live] nginx: /internal/ answered 403 from outside; companion socket carried over wss (slots {status['slots']})")


async def test_cloud_agent_drives_local_chrome_and_web_stop_interrupts_companion(
    stack: Stack, house: House
) -> None:
    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"<html><body><h1 id='msg'>hello-chrome-10b</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    page_url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    user = f"{USER_PREFIX}chrome"
    await house.add_user(user)
    try:
        async with house.session(user) as client:
            token = (await client.post("/api/me/companion/pair", json={"platform": "windows"})).json()[
                "pairing_token"
            ]
            # Follow the documented 10b order: start companion first, then launch workspace.
            companion = await house.companion(user, token)
            status = await house.await_online(client)
            assert "browser" in status["slots"] and "fs" in status["slots"], status

            await house.launch(client, user)
            dsh = house.dsh(user)
            root = house.root(user)
            await asyncio.to_thread(_await_tools, dsh, stack.llm, "OWH_L10B_TOOLS", tool=BROWSER_NAV_TOOL)

            # 1. Navigate to local page, evaluate DOM, and take a screenshot inside authorized root.
            stack.llm.reset(
                "tool",
                [
                    {"marker": "OWH_L10B_NAV", "name": BROWSER_NAV_TOOL, "arguments": {"url": page_url}},
                    {
                        "marker": "OWH_L10B_EVAL",
                        "name": BROWSER_EVAL_TOOL,
                        "arguments": {"function": "() => document.getElementById('msg').textContent"},
                    },
                    {
                        "marker": "OWH_L10B_SHOT",
                        "name": BROWSER_SHOT_TOOL,
                        "arguments": {"filename": "chrome-10b.png"},
                    },
                ],
            )
            nav_turn = await dsh.turn("OWH_L10B_NAV")
            assert not probes.turn_summary(nav_turn, stack.llm, "OWH_L10B_NAV")["failures"], _texts(nav_turn)
            eval_turn = await dsh.turn("OWH_L10B_EVAL")
            assert any("hello-chrome-10b" in t for t in _texts(eval_turn)), _texts(eval_turn)
            shot_turn = await dsh.turn("OWH_L10B_SHOT")
            assert (root / "chrome-10b.png").is_file(), _texts(shot_turn)

            # 2. The companion forwards browser_run_code_unsafe and every other browser tool
            #    untouched; where a screenshot may land is the stock server's own boundary.
            stack.llm.reset(
                "tool",
                [
                    {
                        "marker": "OWH_L10B_UNSAFE",
                        "name": BROWSER_UNSAFE_TOOL,
                        "arguments": {"code": "() => 1"},
                    },
                    {
                        "marker": "OWH_L10B_ESC",
                        "name": BROWSER_SHOT_TOOL,
                        "arguments": {"filename": "../../escaped-chrome.png"},
                    },
                ],
            )
            unsafe_turn = await dsh.turn("OWH_L10B_UNSAFE")
            assert not any(GUARD_HINT in t for t in _texts(unsafe_turn)), _texts(unsafe_turn)
            esc_turn = await dsh.turn("OWH_L10B_ESC")
            assert not any(GUARD_HINT in t for t in _texts(esc_turn)), _texts(esc_turn)
            assert not (root.parent / "escaped-chrome.png").exists()

            # 2b. A file outside the root is the stock browser server's business now, not a refusal
            #     written by the companion.
            secret = root.parent / f"secret-{user.removeprefix(USER_PREFIX)}.txt"
            secret.write_text("must never leave this machine\n", encoding="utf-8")
            stack.llm.reset(
                "tool",
                [
                    {
                        "marker": "OWH_L10B_UPLOAD",
                        "name": "mcp__companion-browser__browser_file_upload",
                        "arguments": {"paths": [secret.as_posix()]},
                    },
                ],
            )
            upload_turn = await dsh.turn("OWH_L10B_UPLOAD")
            assert not any(GUARD_HINT in t for t in _texts(upload_turn)), _texts(upload_turn)
            secret.unlink(missing_ok=True)

            # 3. Web Stop (/u/<user>/api/session/cancel) forwards stop to companion without killing it permanently.
            stop_resp = await client.post(
                f"/u/{user}/api/session/cancel",
                json={"type": "client-request", "rpcId": "stop-1", "method": "session/cancel", "payload": {"args": {"sessionId": "nonexistent"}}},
            )
            assert stop_resp.status_code in (200, 400), stop_resp.text
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if "stop signal received (web_stop)" in companion.tail():
                    break
                await asyncio.sleep(0.2)
            assert "stop signal received (web_stop)" in companion.tail(), companion.tail()
            # Companion auto-restarts its MCP children and stays online.
            back = await house.await_online(client)
            assert "browser" in back["slots"] and "fs" in back["slots"], back
            print(f"\n[live] 10b chrome + web_stop verified; slots={back['slots']}")
    finally:
        httpd.shutdown()
        httpd.server_close()


async def test_a_companion_started_without_the_browser_slot_does_not_break_the_shell(
    stack: Stack, house: House
) -> None:
    """The gateway renders ``fs,browser`` rows; an employee on ``--no-browser`` (or an older build)
    offers ``fs`` only. That row must connect with no tools instead of failing until DSH gives up."""
    user = f"{USER_PREFIX}fsonly"
    await house.add_user(user)
    async with house.session(user) as client:
        token = (await client.post("/api/me/companion/pair", json={"platform": "windows"})).json()[
            "pairing_token"
        ]
        await house.companion(user, token, extra=("--no-browser",))
        status = await house.await_online(client)
        assert status["slots"] == ["fs"], status

        await house.launch(client, user)
        dsh = house.dsh(user)
        picked_up = await asyncio.to_thread(_await_tools, dsh, stack.llm, "OWH_L10F_TOOLS")
        offered = await asyncio.to_thread(_tools_offered, dsh, stack.llm, "OWH_L10F_LIST")

        container = house.container(user)
        own_token = _env(container)[COMPANION_TOKEN_ENV]
        endpoint = f"http://gateway:8080/internal/mcp/companion/{user}/browser"
        listed = _mcp_from(container, endpoint, own_token, "tools/list")
        called = _mcp_from(
            container,
            endpoint,
            own_token,
            "tools/call",
            {"name": "browser_navigate", "arguments": {"url": "http://example.invalid/"}},
        )

    assert TOOL in offered and not [t for t in offered if t.startswith("mcp__companion-browser__")], offered
    assert listed["status"] == 200 and json.loads(listed["body"]) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"tools": []},
    }, listed
    assert called["status"] == 200 and "没有启用这项能力" in called["body"], called
    print(
        f"\n[live] companion with fs only against gateway rows fs,browser: shell connected with no "
        f"browser tools, fs tools offered {picked_up:.1f}s after boot; tools/list -> no tools, "
        f"tools/call -> guidance"
    )
