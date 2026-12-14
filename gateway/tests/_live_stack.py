"""Scaffolding shared by the live modules: the production topology on this engine.

Every live module is opt-in (``OPENHARNESS_LIVE_DOCKER=1``) and skips itself
when the engine or an image is absent. What they share is the shape of
``deploy/docker-compose.dev.yml``:

- three networks — ``<prefix>-edge`` (Nginx), ``<prefix>-ctl`` (internal, the
  socket proxy) and ``<prefix>-open`` (the gateway and every user container);
- docker-socket-proxy, reached only from the control network;
- the gateway as a container, running the working tree read-only from ``/src``,
  so the code under test is what is checked out, not what the image was built with;
- an OpenAI-compatible model stub on this host, which the gateway reaches
  through ``host.docker.internal``.

Docker Desktop cannot route from the host into a user-defined network, and no
container publishes a port any more. So the test's own hands reach a user's DSH
through a raw TCP relay on the open network (``House.forward``): a loopback port
that changes nothing in the bytes, so ``Host: dsh-user-<uid>:3080`` still
arrives as sent and the cookie DSH issues for it still counts. A module that
assembles the gateway's own parts in this process instead — the reaper and its
probe, the run ledger — keeps that style with three helpers: ``ShellRelays``
lets its HTTP clients dial shells by name, ``readiness_in_network`` answers a
``DockerBackend``'s readiness check from next to the shell, and ``llm_door``
stands in for the LLM endpoint a shell is told to call.

Everything a module creates carries its ``openharness-<prefix>`` label or its
``dsh-user-<prefix>-*`` name, and ``cleanup`` removes exactly that.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import docker
import httpx
import pytest

from tests._identity_fixtures import account_fields, id_number_for
import yaml
from docker.errors import DockerException, ImageNotFound, NotFound

from app.proxy.handshake import extract_dsh_auth_cookie
from app.runtime.base import MANAGED_BY, USER_LABEL, Endpoint, container_name, volume_name
from app.runtime.docker_backend import DockerBackend
from app.runtime.token_extractor import extract_launch_token

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_DIR = REPO_ROOT / "gateway"
GATEWAY_IMAGE = "openharness-gateway:dev"
DSH_IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"

live_mark = pytest.mark.skipif(
    not os.environ.get("OPENHARNESS_LIVE_DOCKER"),
    reason="starts real containers; set OPENHARNESS_LIVE_DOCKER=1 to run",
)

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

# A raw TCP relay on the Docker network (see the module docstring).
RELAY = """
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


# --- the engine -----------------------------------------------------------------


# ``(5, 'CreateFile', '拒绝访问')`` is how docker-py reports a refused named pipe.
_ACCESS_DENIED = re.compile(r"\(5, 'CreateFile'|WinError 5|Access is denied|拒绝访问", re.IGNORECASE)


def connect_engine() -> docker.DockerClient:
    """The engine, or a skip: a live module never fails for lack of Docker.

    A pipe that refuses this process is not "no Docker" and must not look like
    it. On Windows a ``python.exe`` that lives under a directory labelled Low
    Mandatory Level runs at Low integrity, and such a process cannot write to
    the engine's pipe; every live module would then skip, all green, having
    tested nothing (PIT-039). That is a fail, with the reason attached.
    """
    try:
        client = docker.from_env(timeout=30)
        client.ping()
    except DockerException as exc:
        if _ACCESS_DENIED.search(str(exc)):
            pytest.fail(
                "the Docker engine refused this process: access denied on its named pipe.\n"
                f"{exc}\n"
                "A skip would hide this. Check the integrity label of the repository "
                "directory (icacls <repo>), see PIT-039."
            )
        pytest.skip(f"Docker engine unreachable: {exc}")
    return client


def require_images(client: docker.DockerClient, *images: str) -> None:
    for image in images:
        try:
            client.images.get(image)
        except ImageNotFound:
            pytest.skip(f"{image} is not present locally")


def is_ours(container: Any, user_id: str) -> bool:
    labels = getattr(container, "attrs", {}).get("Config", {}).get("Labels") or {}
    return labels.get("managed-by") == MANAGED_BY and labels.get(USER_LABEL) == user_id


def exec_in(client: docker.DockerClient, user_id: str, *command: str) -> bytes:
    """Run a command in the user's container. The test may; the gateway never does."""
    result = client.containers.get(container_name(user_id)).exec_run(list(command))
    assert result.exit_code == 0, result.output
    return result.output.strip()


def env_of(container: Any) -> dict[str, str]:
    return dict(item.split("=", 1) for item in container.attrs["Config"]["Env"])


def drop_volume(client: docker.DockerClient, user_id: str) -> None:
    try:
        volume = client.volumes.get(volume_name(user_id))
    except NotFound:
        return
    if (volume.attrs.get("Labels") or {}).get("managed-by") == MANAGED_BY:
        volume.remove(force=True)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _origin_of(url: httpx.URL) -> str:
    """``scheme://host[:port]``, the way a browser reports the page's origin."""
    host = f"[{url.host}]" if ":" in url.host else url.host
    return f"{url.scheme}://{host}" if url.port is None else f"{url.scheme}://{host}:{url.port}"


def pinned(name: str) -> str:
    """An image reference from ``docker/dsh/versions.env``, the single source of the pins."""
    for line in (REPO_ROOT / "docker" / "dsh" / "versions.env").read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == name:
            return value.strip()
    raise AssertionError(f"{name} is not pinned in docker/dsh/versions.env")


def await_http(url: str, timeout: float, detail: Any = None, *, verify: Any = True) -> None:
    """Block until ``url`` answers 200; call it off the event loop."""
    deadline = time.monotonic() + timeout
    last = ""
    with httpx.Client(trust_env=False, timeout=5.0, verify=verify) as http:
        while time.monotonic() < deadline:
            try:
                if http.get(url).status_code == 200:
                    return
            except httpx.HTTPError as exc:
                last = exc.__class__.__name__
            time.sleep(0.3)
    shown = detail() if callable(detail) else (detail or "")
    raise AssertionError(f"{url} did not answer 200 within {timeout:.0f}s ({last})\n{shown}")


def run_in_network(
    client: docker.DockerClient,
    network: str,
    labels: dict[str, str],
    script: str,
    *args: str,
    mounts: dict[str, dict[str, str]] | None = None,
    environment: dict[str, str] | None = None,
    timeout: int = 150,
) -> tuple[int, str]:
    """Run a Python snippet in a throwaway container on ``network``: its exit code and output.

    The current gateway source is mounted read-only and put first on
    ``PYTHONPATH``, so the code under test is the working tree, not whatever
    the image was built with. The working directory is that same tree: with
    ``python -c`` the current directory precedes ``PYTHONPATH``, and the
    image's own ``/app/gateway`` holds the source as it was at build time.
    """
    container = client.containers.create(
        GATEWAY_IMAGE,
        ["python", "-c", script, *args],
        network=network,
        labels=labels,
        working_dir="/src",
        environment={
            "PYTHONPATH": "/src",
            "PYTHONDONTWRITEBYTECODE": "1",
            **(environment or {}),
        },
        volumes={str(GATEWAY_DIR): {"bind": "/src", "mode": "ro"}, **(mounts or {})},
    )
    try:
        container.start()
        result = container.wait(timeout=timeout)
        output = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
        return int(result.get("StatusCode", -1)), output
    finally:
        # v=True only drops anonymous volumes; none of these is a user's.
        container.remove(force=True, v=True)


async def in_network(client: docker.DockerClient, network: str, labels: dict[str, str], script: str, *args: str, **kwargs: Any) -> tuple[int, str]:
    return await asyncio.to_thread(run_in_network, client, network, labels, script, *args, **kwargs)


def write_certs(target: Path) -> Path:
    """A self-signed certificate good for ``127.0.0.1``, as ``scripts/gen_self_signed_cert.py`` makes it."""
    subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "gen_self_signed_cert.py"), "--out-dir", str(target)],
        check=True,
    )
    return target


def forward(
    client: docker.DockerClient, network: str, labels: dict[str, str], prefix: str, username: str
) -> tuple[Any, int]:
    """A relay container on ``network`` and the loopback port that leads through it to ``username``'s DSH.

    The engine accepts the published port before anyone listens behind it, so
    the relay is the one to say when it is up; a connection made earlier is
    just closed.
    """
    port = free_port()
    relay = client.containers.run(
        GATEWAY_IMAGE,
        ["python", "-c", RELAY, container_name(username), "3080", "3080"],
        name=f"{prefix}-relay-{username.removeprefix(f'{prefix}-')}",
        detach=True,
        network=network,
        labels=labels,
        ports={"3080/tcp": ("127.0.0.1", port)},
    )
    deadline = time.monotonic() + 60
    while b"relay listening" not in relay.logs():
        assert time.monotonic() < deadline, relay.logs().decode("utf-8", errors="replace")
        time.sleep(0.2)
    return relay, port


# --- gateway parts assembled in this process -------------------------------------


# The gateway's readiness check, asked from next to the shell.
_FAVICON = """
import asyncio, sys, time
import httpx

async def main():
    deadline = time.monotonic() + 8
    async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
        while True:
            try:
                if (await http.get(f"http://{sys.argv[1]}/favicon.svg")).status_code == 200:
                    return 0
            except httpx.HTTPError:
                pass
            if time.monotonic() >= deadline:
                return 1
            await asyncio.sleep(0.25)

sys.exit(asyncio.run(main()))
"""


def readiness_in_network(client: docker.DockerClient, network: str, labels: dict[str, str]) -> Any:
    """The readiness check of a ``DockerBackend`` assembled in this process.

    The gateway's own check asks ``GET /favicon.svg`` over the Docker network. A
    process on this host cannot, so each poll is a throwaway container next to
    the shell asking instead; it waits a few seconds itself, so a normal boot
    costs one such container and a shell that crashed is noticed on the next.
    """

    async def favicon(endpoint: Endpoint) -> bool:
        code, output = await in_network(client, network, labels, _FAVICON, endpoint.authority)
        assert code in (0, 1), output  # a prober that crashed is a test error, not "not ready"
        return code == 0

    return favicon


class OwnShells(DockerBackend):
    """A ``DockerBackend`` for gateway parts assembled next to a real deployment.

    On 2026-12-10 the gateway matched its shells by label alone, so a backend
    assembled in a test on a machine that also ran a real stack treated that
    stack's shells as its own, and a sweep retired a stopped shell of the
    developer's own stack (the volume stayed). Since 2026-12-11 the gateway also
    checks the network, and these tests use one of their own; the prefix stays as
    the second guard. This backend only ever lists — counts, adopts, sleeps or
    removes — shells whose user id starts with ``user_prefix``.
    """

    def __init__(self, settings: Any, *, user_prefix: str, **options: Any) -> None:
        super().__init__(settings, **options)
        self._user_prefix = user_prefix

    async def list_managed(self) -> list[Any]:
        return [
            shell for shell in await super().list_managed() if shell.user_id.startswith(self._user_prefix)
        ]

    async def list_managed_volumes(self) -> list[Any]:
        return [
            vol
            for vol in await super().list_managed_volumes()
            if vol.user_id.startswith(self._user_prefix)
        ]

    async def measure_volume(self, user_id: str, *, image: str, timeout: float = 30.0) -> Any:
        assert user_id.startswith(self._user_prefix), (
            f"refusing to probe non-test volume for {user_id}"
        )
        return await super().measure_volume(user_id, image=image, timeout=timeout)

    async def delete_volume(self, user_id: str) -> None:
        assert user_id.startswith(self._user_prefix), (
            f"refusing to delete non-test volume for {user_id}"
        )
        return await super().delete_volume(user_id)


class _ThroughRelays(httpx.AsyncBaseTransport):
    def __init__(self, relays: ShellRelays) -> None:
        self._relays = relays
        self._inner = httpx.AsyncHTTPTransport(trust_env=False)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # DSH binds its cookie to the ``Host`` it issued it for, and the gateway
        # sends the container's name; keep that, whatever the caller set.
        authority = request.headers.get("Host") or request.url.netloc.decode("ascii")
        port = await self._relays.port(authority.split(":", 1)[0])
        request.url = request.url.copy_with(host="127.0.0.1", port=port)
        request.headers["Host"] = authority
        return await self._inner.handle_async_request(request)


class ShellRelays:
    """HTTP clients, for a process in this host, that dial shells by name as the gateway does.

    The gateway asks ``http://dsh-user-<uid>:3080`` with ``Host:
    dsh-user-<uid>:3080``, a name that resolves only on the Docker network. Each
    name gets one relay container (``forward``) with a loopback port; a client
    made here sends the request to that port with nothing else changed, so what
    DSH reads is what it reads in production. A shell that is asleep answers
    with a closed connection, as a name that no longer resolves would.
    """

    def __init__(self, client: docker.DockerClient, network: str, labels: dict[str, str], prefix: str) -> None:
        self._client = client
        self._network = network
        self._labels = labels
        self._prefix = prefix
        self._ports: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def client(self, **options: Any) -> httpx.AsyncClient:
        """An ``AsyncClient`` with no environment proxy, whose requests reach shells by name."""
        return httpx.AsyncClient(transport=_ThroughRelays(self), trust_env=False, **options)

    async def port(self, name: str) -> int:
        """The loopback port that leads to ``name``, after starting its relay the first time."""
        if name not in self._ports:
            async with self._lock:
                if name not in self._ports:
                    self._ports[name] = await asyncio.to_thread(self._open, name)
        return self._ports[name]

    def ensure(self, name: str) -> int:
        """The same, for a caller outside the event loop that would rather not pay for the
        relay inside a timed request: a fixture starting a module's relays up front."""
        if name not in self._ports:
            self._ports[name] = self._open(name)
        return self._ports[name]

    def _open(self, name: str) -> int:
        assert name.startswith("dsh-user-"), f"only a shell can be dialled by name here, not {name!r}"
        username = name.removeprefix("dsh-user-")
        return forward(self._client, self._network, self._labels, self._prefix, username)[1]


def llm_door(client: docker.DockerClient, network: str, labels: dict[str, str], prefix: str, stub_port: int) -> Any:
    """The LLM endpoint a shell is told to call, for a setup without a gateway container.

    A shell sends its model calls to ``http://gateway:8080/internal/llm/v1/...``
    (ADR-006), where the gateway forwards them to the model service. Parts
    assembled in this process come without that container, so a relay that
    answers to the name ``gateway`` carries the calls on to the model stub on
    this host. The stub goes by the end of the path, so nothing is rewritten.
    """
    door = client.containers.create(
        GATEWAY_IMAGE,
        ["python", "-c", RELAY, "host.docker.internal", str(stub_port), "8080"],
        name=f"{prefix}-llm-door",
        labels=labels,
    )
    client.networks.get(network).connect(door, aliases=["gateway"])
    door.start()
    deadline = time.monotonic() + 60
    while b"relay listening" not in door.logs():
        assert time.monotonic() < deadline, door.logs().decode("utf-8", errors="replace")
        time.sleep(0.2)
    return door


# --- the model stub and the DSH turn helpers ------------------------------------


def _load_probes() -> Any:
    """``scripts/`` is outside every package, so load the probe suite by path (as ``test_kb_tooling`` does)."""
    path = REPO_ROOT / "scripts" / "verify_v2_contracts.py"
    spec = importlib.util.spec_from_file_location("owh_verify_v2_contracts", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probes = _load_probes()


class StubLlm(probes.LlmStub):
    """The probe suite's OpenAI-compatible stub, plus a ``slow`` mode.

    ``slow`` makes each streaming request answer for ``hold`` seconds: a turn
    that is genuinely in flight for as long as the test needs one to be.
    """

    hold = 0.0

    def respond(self, handler: Any, record: dict, body: dict) -> None:  # type: ignore[override]
        if self.mode != "slow" or body.get("stream") is False:
            return super().respond(handler, record, body)
        chunk = probes._chat_chunk
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True
        pieces = [chunk({"content": "…" if index == 0 else ""}) for index in range(int(self.hold / 0.25))]
        pieces += [
            chunk({"content": f"OWH-SLOW-{record['seq']}"}),
            chunk({}, "stop"),
            chunk({}, usage=dict(probes.LLM_USAGE)),
        ]
        for piece in pieces:
            handler.wfile.write(f"data: {json.dumps(piece, ensure_ascii=False)}\n\n".encode("utf-8"))
            handler.wfile.flush()
            time.sleep(0.25)
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()


class InspectableStubLlm(StubLlm):
    """``StubLlm``, also capturing the exact Authorization header sent upstream."""

    def record(self, path: str, headers: Any, body: Any) -> dict:
        rec = super().record(path, headers, body)
        rec["authorization"] = headers.get("Authorization") or headers.get("authorization") or ""
        return rec


class Dsh:
    """What the probe suite's turn helpers need from a DSH container: a handshake and an RPC door."""

    def __init__(self, handshake: Any) -> None:
        self.hs = handshake
        self.session_id = probes.create_session(self, handshake)

    def rpc(self, handshake: Any, method: str, args: dict, timeout: float = 60.0) -> Any:
        return probes.dsh_rpc(handshake, method, args, timeout=timeout)

    async def turn(self, marker: str) -> dict:
        """One prompt → the agent's requests and this turn's events; the stub decides what the model does."""
        return await asyncio.to_thread(probes.run_turn, self, self.hs, self.session_id, marker)


# --- the stack ------------------------------------------------------------------


@dataclass
class Stack:
    """The production topology on this engine: proxy, containerised gateway, networks, model stub."""

    client: docker.DockerClient
    workdir: Path
    data: Path  # mounted at /data in the gateway; DSH shells bind-mount pieces of it
    port: int  # the gateway's own port, published on loopback for the test's hands
    gateway: Any
    llm: StubLlm
    prefix: str
    admin: tuple[str, str]
    extras: dict[str, Any] = field(default_factory=dict)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def label(self) -> str:
        return f"openharness-{self.prefix}"

    @property
    def labels(self) -> dict[str, str]:
        return {"managed-by": self.label}

    @property
    def network_edge(self) -> str:
        return f"{self.prefix}-edge"

    @property
    def network_ctl(self) -> str:
        return f"{self.prefix}-ctl"

    @property
    def network_open(self) -> str:
        return f"{self.prefix}-open"

    def logs(self) -> str:
        """The gateway's whole output, for failure messages."""
        return self.gateway.logs().decode("utf-8", errors="replace")

    def await_healthy(self, timeout: float = 120.0) -> None:
        """Block until the gateway answers ``/healthz``; call it off the event loop."""
        await_http(f"{self.base}/healthz", timeout, lambda: self.logs()[-2500:])

    def cleanup(self) -> None:
        cleanup(self.client, self.prefix)


def cleanup(client: docker.DockerClient, prefix: str) -> None:
    """Remove only what one module names: its labelled stack, the shells the gateway made, and volumes."""
    for container in client.containers.list(all=True, filters={"label": f"managed-by=openharness-{prefix}"}):
        container.remove(force=True, v=True)
    for container in client.containers.list(all=True, filters={"name": f"dsh-user-{prefix}-"}):
        user_id = (container.labels or {}).get(USER_LABEL) or ""
        try:
            if is_ours(container, user_id):
                container.remove(force=True, v=True)
        except NotFound:
            pass
        drop_volume(client, user_id)
    for suffix in ("edge", "ctl", "open", "reborn"):
        try:
            client.networks.get(f"{prefix}-{suffix}").remove()
        except NotFound:
            pass


def _await_proxy(client: docker.DockerClient, prefix: str, labels: dict[str, str]) -> None:
    """The proxy sits on an internal network, whose containers publish no port: ask it from inside."""
    ping = (
        "import sys, urllib.request\n"
        f"sys.exit(0 if urllib.request.urlopen('http://{prefix}-proxy:2375/_ping', timeout=3).status == 200 else 1)\n"
    )
    deadline = time.monotonic() + 60
    while True:
        prober = client.containers.run(
            GATEWAY_IMAGE, ["python", "-c", ping], network=f"{prefix}-ctl", labels=labels, detach=True
        )
        try:
            if prober.wait(timeout=30).get("StatusCode") == 0:
                return
        finally:
            prober.remove(force=True, v=True)
        assert time.monotonic() < deadline, "docker-socket-proxy did not answer /_ping"
        time.sleep(0.5)


def bring_up(
    client: docker.DockerClient,
    workdir: Path,
    prefix: str,
    llm: StubLlm,
    *,
    admin: tuple[str, str],
    subkey: str = "sk-live-test-dummy",
    gateway_env: dict[str, str] | None = None,
    drain_seconds: int = 15,
) -> Stack:
    """Stand up the topology under ``prefix``; the caller has already started ``llm``."""
    data = workdir / "data"
    shutil_target = data / "presets" / "default"
    shutil_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "data" / "presets" / "default", shutil_target)
    preset_path = shutil_target / "preset.yaml"
    preset = yaml.safe_load(preset_path.read_text(encoding="utf-8"))
    preset["llm"]["base_url"] = f"http://host.docker.internal:{llm.port}/v1"
    preset_path.write_text(yaml.safe_dump(preset, sort_keys=False, allow_unicode=True), encoding="utf-8")

    labels = {"managed-by": f"openharness-{prefix}"}
    network_edge, network_ctl, network_open = (f"{prefix}-{name}" for name in ("edge", "ctl", "open"))
    for name, internal in ((network_edge, False), (network_ctl, True), (network_open, False)):
        client.networks.create(name, driver="bridge", internal=internal, labels=labels)
    client.containers.run(
        pinned("DOCKER_SOCKET_PROXY_IMAGE"),
        name=f"{prefix}-proxy",
        detach=True,
        network=network_ctl,
        labels=labels,
        environment=PROXY_ENV,
        volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "ro"}},
    )
    _await_proxy(client, prefix, labels)

    port = free_port()
    environment = {
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": "/src",
        "DATA_DIR": "/data",
        # What the engine must see when the gateway bind-mounts pieces of /data into a shell.
        "HOST_DATA_DIR": str(data),
        "DOCKER_NETWORK": network_open,
        "DOCKER_HOST": f"tcp://{prefix}-proxy:2375",
        "PUBLIC_ORIGIN": "https://portal.local:8443",
        "CONTAINER_START_TIMEOUT_SECONDS": "120",
        "GATEWAY_SECRET": f"{prefix}-unit-test-secret-0123456789abcdef",
        "INTERNAL_GATEWAY_URL": "http://gateway:8080",
        "OPENHARNESS_LLM_SUBKEY": subkey,
        # The test's hands reach the gateway over plain loopback HTTP.
        "COOKIE_SECURE": "false",
        "ALLOW_INSECURE_COOKIES": "true",
        "BOOTSTRAP_ADMIN_ID_NUMBER": id_number_for(admin[0]),
        "OWH_TEST_BOOTSTRAP_ALIAS": admin[0],
        "BOOTSTRAP_ADMIN_PASSWORD": admin[1],
    }
    # A module adds to the environment, or drops a default by passing ``None`` for it.
    for name, value in (gateway_env or {}).items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    gateway = client.containers.create(
        GATEWAY_IMAGE,
        [
            "uvicorn",
            "tests._live_gateway:create_test_app",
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
            str(drain_seconds),
        ],
        name=f"{prefix}-gateway",
        labels=labels,
        working_dir="/src",
        stop_signal="SIGTERM",
        environment=environment,
        ports={"8080/tcp": ("127.0.0.1", port)},
        volumes={
            str(GATEWAY_DIR): {"bind": "/src", "mode": "ro"},
            str(data): {"bind": "/data", "mode": "rw"},
        },
    )
    client.networks.get(network_edge).connect(gateway, aliases=["gateway"])
    client.networks.get(network_open).connect(gateway, aliases=["gateway"])
    client.networks.get(network_ctl).connect(gateway)
    gateway.start()
    stack = Stack(
        client=client,
        workdir=workdir,
        data=data,
        port=port,
        gateway=gateway,
        llm=llm,
        prefix=prefix,
        admin=admin,
    )
    await_http(f"{stack.base}/healthz", timeout=120, detail=lambda: stack.logs()[-2500:])
    return stack


@contextmanager
def standing_stack(
    workdir: Path, prefix: str, *, admin: tuple[str, str], stub: type[StubLlm] = StubLlm, **options: Any
) -> Iterator[Stack]:
    """The model stub and the topology, up for the body and down however it ends."""
    client = connect_engine()
    require_images(client, DSH_IMAGE, GATEWAY_IMAGE, pinned("DOCKER_SOCKET_PROXY_IMAGE"))
    cleanup(client, prefix)  # what an aborted earlier run left behind
    llm = stub("127.0.0.1")
    llm.start()
    try:
        stack = bring_up(client, workdir, prefix, llm, admin=admin, **options)
    except BaseException:
        llm.stop()
        cleanup(client, prefix)
        client.close()
        raise
    try:
        yield stack
    finally:
        llm.stop()
        cleanup(client, prefix)
        client.close()


def start_nginx(
    stack: Stack, certs: Path, *, https_port: int | None = None, http_port: int | None = None
) -> tuple[Any, int, ssl.SSLContext]:
    """Nginx from the repo's own config, on the edge network as ``deploy/`` runs it.

    A self-signed certificate good for ``127.0.0.1`` is written to ``certs``
    first; the returned context trusts it. Waits until ``/healthz`` answers.
    """
    write_certs(certs)
    https_port = https_port or free_port()
    ports = {"443/tcp": ("127.0.0.1", https_port)}
    if http_port is not None:
        ports["80/tcp"] = ("127.0.0.1", http_port)
    nginx = stack.client.containers.run(
        pinned("NGINX_IMAGE"),
        name=f"{stack.prefix}-nginx",
        detach=True,
        network=stack.network_edge,
        labels=stack.labels,
        ports=ports,
        environment={
            "PUBLIC_ORIGIN": f"https://127.0.0.1:{https_port}",
            "NGINX_ENVSUBST_FILTER": "^PUBLIC_ORIGIN$",
        },
        volumes={
            str((REPO_ROOT / "deploy" / "nginx" / "dsh-portal.conf").resolve()): {
                "bind": "/etc/nginx/templates/default.conf.template",
                "mode": "ro",
            },
            str(certs.resolve()): {"bind": "/etc/nginx/certs", "mode": "ro"},
        },
    )
    context = ssl.create_default_context(cafile=str(certs / "portal.crt"))
    await_http(
        f"https://127.0.0.1:{https_port}/healthz",
        30,
        nginx.logs().decode("utf-8", errors="replace")[-1500:],
        verify=context,
    )
    exit_code, output = nginx.exec_run("nginx -t")
    assert exit_code == 0, output
    return nginx, https_port, context


# --- per-test hands -------------------------------------------------------------


class House:
    """Per-test helpers over a shared stack; everything a test starts is stopped with it.

    A module subclasses it with its own ``ADMIN``, ``USER_PASSWORD`` and
    ``USER_PREFIX``, and with whatever else its tests share.
    """

    ADMIN: tuple[str, str]
    USER_PASSWORD: str
    USER_PREFIX: str
    # A module whose browser enters through Nginx sets both: where every
    # session starts, and the context that trusts that Nginx's certificate.
    origin: str | None = None
    tls: Any = True

    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.users: list[str] = []
        self.relays: list[Any] = []

    def container(self, username: str) -> Any:
        return self.stack.client.containers.get(container_name(username))

    @asynccontextmanager
    async def session(
        self,
        username: str,
        *,
        base: str | None = None,
        verify: Any = None,
        password: str | None = None,
    ) -> AsyncIterator[httpx.AsyncClient]:
        """A logged-in browser session, sending the ``Origin`` a browser would."""
        base = base or self.origin or self.stack.base
        async with httpx.AsyncClient(
            base_url=base,
            verify=self.tls if verify is None else verify,
            trust_env=False,
            timeout=240.0,
        ) as client:
            login = await client.post(
                "/login",
                json={"id_number": id_number_for(username), "password": password or self.USER_PASSWORD},
                headers={"Origin": base},
            )
            assert login.status_code == 200, login.text
            client.headers["Origin"] = base
            yield client

    async def add_user(self, username: str) -> None:
        async with self.session(self.ADMIN[0], password=self.ADMIN[1]) as admin:
            created = await admin.post(
                "/api/admin/users",
                json={**account_fields(username), "password": self.USER_PASSWORD, "role": "default", "is_admin": False},
            )
            assert created.status_code == 201, created.text
        self.users.append(username)

    async def launch(self, client: httpx.AsyncClient, username: str) -> float:
        """``POST /api/me/container/launch`` as the portal sends it; returns the seconds it took.

        A browser's POST always carries an ``Origin``, and the gateway refuses a
        write without one, so this sends it even when the caller built its own
        client instead of ``session()``.
        """
        origin = client.headers.get("Origin") or _origin_of(client.base_url)
        started = time.monotonic()
        launched = await client.post("/api/me/container/launch", headers={"Origin": origin})
        took = time.monotonic() - started
        assert launched.status_code == 200 and launched.json().get("ready") is True, launched.text
        return took

    def forward(self, username: str) -> int:
        """A loopback port leading to ``username``'s DSH; the relay goes when the test does."""
        relay, port = forward(self.stack.client, self.stack.network_open, self.stack.labels, self.stack.prefix, username)
        self.relays.append(relay)
        return port

    def dsh(self, username: str) -> Dsh:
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
                            return Dsh(handshake)
                        failure = f"handshake: HTTP {response.status_code} {response.text[:200]}"
                time.sleep(0.5)
        raise AssertionError(failure)

    def cleanup(self) -> None:
        for relay in self.relays:
            relay.remove(force=True, v=True)
        for username in self.users:
            try:
                container = self.container(username)
            except NotFound:
                pass
            else:
                if is_ours(container, username):
                    container.remove(force=True, v=True)
            drop_volume(self.stack.client, username)
