"""Layer-4 live test against a real Docker engine (opt-in).

Not part of the default run: it starts real containers from the locked image.
Enable with ``OPENHARNESS_LIVE_DOCKER=1`` and skip automatically when the
engine or the image is absent (run with ``-rs`` to see a skip's reason)::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_docker_backend_live.py -s -v -rs

过关标准: 本机 Docker 联调可按不同用户拉起独立容器并探通 /favicon.svg.

``DockerBackend`` under test runs in this process, on the host. What stands in
for the gateway's own place on the network is a throwaway container next to
each shell: Docker Desktop cannot route from the host into a user-defined
network, and no container publishes a port any more. The relay of
``tests/_live_stack.py`` carries what has to start on the host.
Everything it creates is named ``l4live-*`` or ``dsh-user-l4live-*`` and is
removed afterwards.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import docker
import httpx
import pytest
from docker.errors import NotFound

from app.auth.llm_tokens import LLM_TOKEN_PREFIX, parse_and_verify_llm_token
from app.config import LLM_TOKEN_ENV, Settings
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.presets.schemas import PATCH_MOUNT, PERSONAL_VOLUME, SKILLS_MOUNT
from app.runtime.base import (
    CONTAINER_PORT,
    LOG_TAIL_LINES,
    MANAGED_BY,
    SHELL_ID_LABEL,
    USER_LABEL,
    ROLE_LABEL,
    ContainerStillRunningError,
    Endpoint,
    container_name,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend
from app.runtime.token_extractor import extract_launch_token
from tests._live_stack import (
    DSH_IMAGE as IMAGE,
    OwnShells,
    REPO_ROOT,
    cleanup,
    connect_engine,
    exec_in as _exec,
    forward,
    live_mark,
    require_images,
)

pytestmark = live_mark

PREFIX = "l4live"
NETWORK = f"{PREFIX}-open"
# A second network for the test about a stack that was brought down and up.
REBORN = f"{PREFIX}-reborn"
LABELS = {"managed-by": f"openharness-{PREFIX}"}
USERS = ("l4live-a", "l4live-b", "l4live-n")
SUBKEY = "sk-live-test-dummy"
GATEWAY_SECRET = b"l4live-unit-test-secret-0123456789abcdef"


@dataclass
class LiveRig:
    client: docker.DockerClient
    workdir: Path
    spec: Any  # ContainerLaunchSpec rendered from data/presets/default


def _backend(live: LiveRig, *, readiness: Any = None, **settings: Any) -> DockerBackend:
    values: dict[str, Any] = {
        "data_dir": live.workdir,
        # The stack's own network, never the default name a real deployment uses.
        "docker_network": NETWORK,
        "allow_insecure_cookies": True,
        "container_start_timeout_seconds": 120,
        "_env_file": None,
    }
    values.update(settings)
    # Scope list_managed() to this module's prefix so a running dev stack on the
    # same Docker engine does not consume MAX_RUNNING_CONTAINERS (PIT-041).
    return OwnShells(
        Settings(**values),
        user_prefix=f"{PREFIX}-",
        readiness=readiness,
        secrets=lambda name: SUBKEY,
        gateway_secret=GATEWAY_SECRET,
    )


def _environment(client: docker.DockerClient, user_id: str) -> dict[str, str]:
    env = client.containers.get(container_name(user_id)).attrs["Config"]["Env"]
    return dict(item.split("=", 1) for item in env)


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveRig]:
    client = connect_engine()
    require_images(client, IMAGE)
    presets = REPO_ROOT / "data" / "presets"
    if not (presets / "default" / "preset.yaml").is_file():
        pytest.skip("data/presets/default/preset.yaml is missing")
    # Shells are removed with v=False so that nothing ever deletes the personal
    # volume. That is leak-free only while every volume the image declares is
    # one the backend mounts itself; a new image must not slip past unnoticed.
    declared = set(client.images.get(IMAGE).attrs["Config"].get("Volumes") or {})
    uncovered = declared - {PERSONAL_VOLUME}
    assert not uncovered, (
        f"{IMAGE} declares volumes {sorted(uncovered)} that no mount covers: "
        "removed shells would leak anonymous volumes"
    )
    workdir = tmp_path_factory.mktemp("l4-live")
    # The real role preset, rendered exactly as Layer 3 hands it to Layer 4.
    spec = PresetInjector(PresetManager(presets), workdir / "rendered").render("default")
    cleanup(client, PREFIX)
    client.networks.create(NETWORK, labels=LABELS)
    yield LiveRig(client=client, workdir=workdir, spec=spec)
    cleanup(client, PREFIX)
    client.close()


class InNetworkCurl:
    """Readiness and raw HTTP probes from a throwaway container on the network.

    Docker Desktop cannot route from the host into a user-defined network, so
    ``curl`` running next to the user container stands in for the gateway's own
    ``GET /favicon.svg`` (on a Linux host that default probe reaches the
    container directly).
    """

    def __init__(self, client: docker.DockerClient, network: str = NETWORK) -> None:
        self._client = client
        self._network = network
        self.probes = 0

    async def __call__(self, url: str) -> int:
        """The HTTP status ``GET url`` answers in the network."""
        status, body = await self.curl("-sS", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}", url)
        assert status == 0, body
        return int(body)

    async def favicon(self, endpoint: Endpoint) -> bool:
        status, _ = await self.curl("-fsS", "-m", "5", "-o", "/dev/null", f"{endpoint.base_url}/favicon.svg")
        return status == 0

    async def curl(self, *args: str) -> tuple[int, bytes]:
        self.probes += 1
        return await asyncio.to_thread(self._curl, args)

    def _curl(self, args: tuple[str, ...]) -> tuple[int, bytes]:
        container = self._client.containers.create(
            IMAGE,
            list(args),
                network=self._network,
                entrypoint=["curl"],
            labels=LABELS,
        )
        try:
            container.start()
            status = container.wait(timeout=30).get("StatusCode", -1)
            return status, container.logs(stdout=True, stderr=False)
        finally:
            # v=True drops the anonymous /home/node/.dsh volume this image declares.
            container.remove(force=True, v=True)


async def test_two_users_get_independent_hardened_containers(live: LiveRig) -> None:
    prober = InNetworkCurl(live.client)
    backend = _backend(live, readiness=prober.favicon)
    try:
        started = time.monotonic()
        alice = await backend.ensure_running("l4live-a", role="default", spec=live.spec)
        cold_a = time.monotonic() - started
        started = time.monotonic()
        bob = await backend.ensure_running("l4live-b", role="default", spec=live.spec)
        cold_b = time.monotonic() - started

        # The name is the address: stable across restarts, the same port for everyone.
        assert alice == Endpoint(host="dsh-user-l4live-a", port=CONTAINER_PORT)
        assert bob == Endpoint(host="dsh-user-l4live-b", port=CONTAINER_PORT)
        assert await prober(f"{alice.base_url}/favicon.svg") == 200
        # Bare / is 401 until the launch handshake (upstream contract).
        assert await prober(f"{bob.base_url}/") == 401

        for user_id in USERS[:2]:
            attrs = live.client.containers.get(container_name(user_id)).attrs
            host_config = attrs["HostConfig"]
            assert host_config["Memory"] == 2 * 1024**3
            assert host_config["NanoCpus"] == 2_000_000_000
            assert host_config["PidsLimit"] == 256
            assert host_config["CapDrop"] == ["ALL"]
            assert host_config["SecurityOpt"] == ["no-new-privileges:true"]
            assert host_config["LogConfig"]["Config"] == {"max-size": "10m", "max-file": "3"}
            # Reachable on the shared network only: nothing is published on the host.
            assert not host_config.get("PortBindings")
            assert NETWORK in attrs["NetworkSettings"]["Networks"]
            labels = attrs["Config"]["Labels"]
            assert labels["managed-by"] == MANAGED_BY
            assert labels[USER_LABEL] == user_id
            assert labels[ROLE_LABEL] == "default"
            # The personal volume is the only writable mount.
            mounts = {mount["Destination"]: mount for mount in attrs["Mounts"]}
            personal = mounts[PERSONAL_VOLUME]
            assert personal["Type"] == "volume"
            assert personal["Name"] == volume_name(user_id)
            assert personal["RW"] is True
            assert mounts[SKILLS_MOUNT]["RW"] is False
            assert mounts[PATCH_MOUNT]["RW"] is False
            # uid 1000 from the image, copied up by Docker into the fresh volume.
            assert _exec(live.client, user_id, "id", "-u") == b"1000"
            environment = _environment(live.client, user_id)
            assert environment["DSH_TELEMETRY_MODE"] == "DISABLED"
            assert environment["DSH_BUNDLED_SKILL_DIR"] == SKILLS_MOUNT
            # The real upstream key stays in the gateway; the shell presents a
            # derived token that names this very shell.
            assert "OPENHARNESS_LLM_SUBKEY" not in environment
            assert SUBKEY not in " ".join(environment.values())
            token = environment[LLM_TOKEN_ENV]
            assert token.startswith(LLM_TOKEN_PREFIX)
            claims = parse_and_verify_llm_token(GATEWAY_SECRET, token)
            assert claims is not None
            assert (claims.user_id, claims.role, claims.shell_id) == (
                user_id,
                "default",
                labels[SHELL_ID_LABEL],
            )
            # No public origin here, so the shell trusts exactly its own name.
            assert environment["DSH_TRUSTED_HOSTS"] == container_name(user_id)

        listed = {item.user_id for item in await backend.list_managed()}
        assert listed == {"l4live-a", "l4live-b"}
        print(f"\n[live] cold start: l4live-a {cold_a:.2f}s, l4live-b {cold_b:.2f}s over {prober.probes} in-network probes")
    finally:
        await backend.aclose()


async def test_launch_token_handshake_works_end_to_end(live: LiveRig) -> None:
    """Tail logs -> newest token -> one-time handshake -> authenticated page."""
    prober = InNetworkCurl(live.client)
    backend = _backend(live, readiness=prober.favicon)
    user_id = "l4live-a"
    try:
        await backend.ensure_running(user_id, role="default", spec=live.spec)
        logs = await backend.read_tail_logs(user_id)
        assert len(logs.splitlines()) <= LOG_TAIL_LINES
        # The launch-time override keeps session-telemetry-otel from failing.
        assert "ValidationError" not in logs
        token = extract_launch_token(logs)
        assert token, "no launch token in the container log"

        # The handshake as the gateway performs it: by name, with that name as Host.
        relay, port = await asyncio.to_thread(forward, live.client, NETWORK, LABELS, PREFIX, user_id)
        authority = f"{container_name(user_id)}:3080"
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=5, follow_redirects=False) as http:
                handshake = await http.get(
                    f"http://127.0.0.1:{port}/", params={"token": token}, headers={"Host": authority}
                )
                assert handshake.status_code == 303
                names = [name for name in handshake.cookies if name.startswith("dsh-auth-")]
                assert names, "the handshake minted no dsh-auth-* cookie"
                page = await http.get(f"http://127.0.0.1:{port}/", headers={"Host": authority})
                assert page.status_code == 200
                assert b"<html" in page.content.lower()
        finally:
            relay.remove(force=True, v=True)
    finally:
        await backend.aclose()


async def test_stop_and_remove_keep_the_personal_volume_across_shells(live: LiveRig) -> None:
    prober = InNetworkCurl(live.client)
    backend = _backend(live, readiness=prober.favicon)
    try:
        name = container_name("l4live-a")
        first = await backend.ensure_running("l4live-a", role="default", spec=live.spec)
        shell_id = live.client.containers.get(name).id
        _exec(live.client, "l4live-a", "sh", "-c", "echo kept > /home/node/.dsh/marker.txt")

        await backend.stop("l4live-a")
        assert await backend.get_endpoint("l4live-a") is None
        assert live.client.volumes.get(volume_name("l4live-a")).name == volume_name("l4live-a")

        # Warm wake: the same shell is started again under the same name.
        started = time.monotonic()
        warm = await backend.ensure_running("l4live-a", role="default", spec=live.spec)
        warm_seconds = time.monotonic() - started
        assert live.client.containers.get(name).id == shell_id
        # Docker hands out a new address on every start; the name is what stays.
        assert warm == first
        assert _exec(live.client, "l4live-a", "cat", "/home/node/.dsh/marker.txt") == b"kept"

        with pytest.raises(ContainerStillRunningError):
            await backend.remove("l4live-a")
        await backend.stop("l4live-a")
        await backend.remove("l4live-a")
        with pytest.raises(NotFound):
            live.client.containers.get(name)
        assert live.client.volumes.get(volume_name("l4live-a")).name == volume_name("l4live-a")

        # Back from a wiped shell: a brand-new container on the very same volume.
        started = time.monotonic()
        fresh = await backend.ensure_running("l4live-a", role="default", spec=live.spec)
        rebuilt_seconds = time.monotonic() - started
        assert live.client.containers.get(name).id != shell_id
        assert _exec(live.client, "l4live-a", "cat", "/home/node/.dsh/marker.txt") == b"kept"
        assert await prober(f"{fresh.base_url}/favicon.svg") == 200
        print(f"\n[live] warm wake {warm_seconds:.2f}s, rebuild after remove {rebuilt_seconds:.2f}s")
    finally:
        await backend.aclose()


async def test_a_stopped_shell_that_outlived_its_network_is_rebuilt(live: LiveRig) -> None:
    """``docker compose down`` removes the network under stopped shells and ``up``
    builds it again under a new id; the daemon then refuses to start them."""
    client = live.client
    try:
        client.networks.get(REBORN).remove()
    except NotFound:
        pass
    network = client.networks.create(REBORN, labels=LABELS)
    prober = InNetworkCurl(client, network=REBORN)
    backend = _backend(live, readiness=prober.favicon, docker_network=REBORN)
    try:
        user = "l4live-r"
        name = container_name(user)
        first = await backend.ensure_running(user, role="default", spec=live.spec)
        old_id = client.containers.get(name).id
        old_network = client.containers.get(name).attrs["NetworkSettings"]["Networks"][REBORN]["NetworkID"]
        _exec(client, user, "sh", "-c", "echo kept > /home/node/.dsh/marker.txt")
        await backend.stop(user)

        # The stack goes down and comes back up: same name, another network.
        network.remove()
        network = client.networks.create(REBORN, labels=LABELS)
        assert network.id != old_network
        # The premise, on a real engine: the daemon will not start the old shell.
        with pytest.raises(docker.errors.APIError, match="network"):
            client.containers.get(name).start()

        started = time.monotonic()
        endpoint = await backend.ensure_running(user, role="default", spec=live.spec)
        seconds = time.monotonic() - started
        attrs = client.containers.get(name).attrs
        assert attrs["Id"] != old_id
        assert attrs["NetworkSettings"]["Networks"][REBORN]["NetworkID"] == network.id
        assert endpoint == first
        assert _exec(client, user, "cat", "/home/node/.dsh/marker.txt") == b"kept"
        assert await prober(f"{endpoint.base_url}/favicon.svg") == 200
        print(f"\n[live] a shell that outlived its network was rebuilt in {seconds:.2f}s, volume kept")
    finally:
        await backend.aclose()


# --- the gateway's own traffic to a shell: by name, and trusted under that name ---------


async def test_dsh_trusts_the_name_the_gateway_dials(live: LiveRig) -> None:
    """DSH trusts its own IP but not its own name; the launch env must add the name.

    The IP changes on every restart, so the gateway dials by name and the
    WebSocket channel handshakes with ``Host: dsh-user-<uid>:3080``.
    """
    prober = InNetworkCurl(live.client)
    backend = _backend(live, readiness=prober.favicon)
    try:
        started = time.monotonic()
        endpoint = await backend.ensure_running("l4live-n", role="default", spec=live.spec)
        cold = time.monotonic() - started
        assert endpoint == Endpoint(host="dsh-user-l4live-n", port=CONTAINER_PORT)

        attrs = live.client.containers.get(container_name("l4live-n")).attrs
        assert NETWORK in attrs["NetworkSettings"]["Networks"]
        assert _environment(live.client, "l4live-n")["DSH_TRUSTED_HOSTS"] == "dsh-user-l4live-n"

        # From inside the network, by container name: ready, handshake, WebSocket.
        status, _ = await prober.curl("-fsS", "-m", "5", "-o", "/dev/null", f"{endpoint.base_url}/favicon.svg")
        assert status == 0
        token = extract_launch_token(await backend.read_tail_logs("l4live-n"))
        assert token, "no launch token in the container log"
        status, head = await prober.curl("-sS", "-m", "5", "-i", f"{endpoint.base_url}/?token={token}")
        assert status == 0
        assert b"303" in head.split(b"\r\n", 1)[0]
        cookie = re.search(rb"dsh-auth-[\w-]+=[^;\s]+", head)
        assert bool(cookie), "the handshake minted no dsh-auth-* cookie"
        key = base64.b64encode(os.urandom(16)).decode()
        # curl gives up with exit 28 after 3 s, once the upgrade head is in.
        _, upgrade = await prober.curl(
            "-sS",
            "-m",
            "3",
            "-i",
            "--http1.1",
            "-H",
            "Connection: Upgrade",
            "-H",
            "Upgrade: websocket",
            "-H",
            f"Sec-WebSocket-Key: {key}",
            "-H",
            "Sec-WebSocket-Version: 13",
            "-H",
            f"Cookie: {cookie.group(0).decode()}",
            f"{endpoint.base_url}/api/remote.mux",
        )
        assert upgrade.split(b"\r\n", 1)[0].endswith(b"101 Switching Protocols")
        print(f"\n[live] cold start {cold:.2f}s; handshake and WebSocket upgrade by name, {prober.probes} in-network probes")
    finally:
        await backend.aclose()
