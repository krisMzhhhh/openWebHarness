"""Layer-4 live test against a real Docker engine (opt-in).

Not part of the default run: it starts real containers from the locked image.
Enable with ``OPENHARNESS_LIVE_DOCKER=1`` and skip automatically when the
engine or the image is absent::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_docker_backend_live.py -s -v

过关标准: 本机 Docker 联调可按不同用户拉起独立容器并探通 /favicon.svg.
Everything it creates is named ``l4live-*`` and removed afterwards.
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
from docker.errors import DockerException, ImageNotFound, NotFound

from app.config import Settings
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.presets.schemas import PATCH_MOUNT, PERSONAL_VOLUME, SKILLS_MOUNT
from app.runtime.base import (
    CONTAINER_PORT,
    LOG_TAIL_LINES,
    MANAGED_BY,
    USER_LABEL,
    ContainerStillRunningError,
    Endpoint,
    container_name,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend
from app.runtime.token_extractor import extract_launch_token

pytestmark = pytest.mark.skipif(
    not os.environ.get("OPENHARNESS_LIVE_DOCKER"),
    reason="starts real containers; set OPENHARNESS_LIVE_DOCKER=1 to run",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
NETWORK = "openharness-l4live"
USERS = ("l4live-a", "l4live-b", "l4live-n")
SUBKEY = "sk-live-test-dummy"


@dataclass
class LiveRig:
    client: docker.DockerClient
    workdir: Path
    settings: Settings
    spec: Any  # ContainerLaunchSpec rendered from data/presets/default


def _is_ours(container: Any, user_id: str) -> bool:
    labels = container.attrs.get("Config", {}).get("Labels") or {}
    return labels.get("managed-by") == MANAGED_BY and labels.get(USER_LABEL) == user_id


def _cleanup(client: docker.DockerClient) -> None:
    """Remove only what this module names: its own containers, volumes and network."""
    for user_id in USERS:
        name = container_name(user_id)
        try:
            container = client.containers.get(name)
            if _is_ours(container, user_id):
                container.remove(force=True, v=True)
        except NotFound:
            pass
        try:
            volume = client.volumes.get(volume_name(user_id))
            if (volume.attrs.get("Labels") or {}).get("managed-by") == MANAGED_BY:
                volume.remove(force=True)
        except NotFound:
            pass
    try:
        client.networks.get(NETWORK).remove()
    except NotFound:
        pass


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveRig]:
    client = docker.from_env(timeout=30)
    try:
        client.ping()
    except DockerException as exc:
        pytest.skip(f"Docker engine unreachable: {exc}")
    try:
        client.images.get(IMAGE)
    except ImageNotFound:
        pytest.skip(f"{IMAGE} is not built (see docker/dsh/Dockerfile)")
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
    settings = Settings(
        data_dir=workdir,
        allow_insecure_cookies=True,
        container_start_timeout_seconds=120,
    )
    # The real role preset, rendered exactly as Layer 3 hands it to Layer 4.
    spec = PresetInjector(PresetManager(presets), workdir / "rendered").render("default")
    _cleanup(client)
    yield LiveRig(client=client, workdir=workdir, settings=settings, spec=spec)
    _cleanup(client)
    client.close()


def _backend(live: LiveRig, *, readiness: Any = None, **settings: Any) -> DockerBackend:
    values: dict[str, Any] = {
        "data_dir": live.workdir,
        "allow_insecure_cookies": True,
        "container_start_timeout_seconds": 120,
    }
    values.update(settings)
    return DockerBackend(Settings(**values), readiness=readiness, secrets=lambda name: SUBKEY)


def _environment(client: docker.DockerClient, user_id: str) -> dict[str, str]:
    env = client.containers.get(container_name(user_id)).attrs["Config"]["Env"]
    return dict(item.split("=", 1) for item in env)


def _exec(client: docker.DockerClient, user_id: str, *command: str) -> bytes:
    """Run a command in the user's container. The test may; the gateway never does."""
    result = client.containers.get(container_name(user_id)).exec_run(list(command))
    assert result.exit_code == 0, result.output
    return result.output.strip()


# --- host_port mode (Windows dev): loopback + a port Docker picks ----------------


async def test_two_users_get_independent_hardened_containers(live: LiveRig) -> None:
    backend = _backend(live)
    try:
        started = time.monotonic()
        alice = await backend.ensure_running("l4live-a", role="default", spec=live.spec)
        cold_a = time.monotonic() - started
        started = time.monotonic()
        bob = await backend.ensure_running("l4live-b", role="default", spec=live.spec)
        cold_b = time.monotonic() - started

        assert alice.host == bob.host == "127.0.0.1"
        assert alice.port != bob.port
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            favicon = await http.get(f"{alice.base_url}/favicon.svg")
            assert favicon.status_code == 200
            # Bare / is 401 until the launch handshake (upstream contract).
            assert (await http.get(f"{bob.base_url}/")).status_code == 401

        for user_id in USERS[:2]:
            attrs = live.client.containers.get(container_name(user_id)).attrs
            host_config = attrs["HostConfig"]
            assert host_config["Memory"] == 2 * 1024**3
            assert host_config["NanoCpus"] == 2_000_000_000
            assert host_config["PidsLimit"] == 256
            assert host_config["CapDrop"] == ["ALL"]
            assert host_config["SecurityOpt"] == ["no-new-privileges:true"]
            assert host_config["LogConfig"]["Config"] == {"max-size": "10m", "max-file": "3"}
            binding = host_config["PortBindings"][f"{CONTAINER_PORT}/tcp"]
            assert binding == [{"HostIp": "127.0.0.1", "HostPort": ""}]
            labels = attrs["Config"]["Labels"]
            assert labels["managed-by"] == MANAGED_BY
            assert labels[USER_LABEL] == user_id
            assert labels["openharness.role"] == "default"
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
            assert environment["OPENHARNESS_LLM_SUBKEY"] == SUBKEY
            assert environment["DSH_BUNDLED_SKILL_DIR"] == SKILLS_MOUNT

        listed = {item.user_id for item in await backend.list_managed()}
        assert {"l4live-a", "l4live-b"} <= listed
        print(f"\n[live] cold start: l4live-a {cold_a:.2f}s, l4live-b {cold_b:.2f}s")
    finally:
        await backend.aclose()


async def test_launch_token_handshake_works_end_to_end(live: LiveRig) -> None:
    """Tail logs -> newest token -> one-time handshake -> authenticated page."""
    backend = _backend(live)
    try:
        alice = await backend.ensure_running("l4live-a", role="default", spec=live.spec)
        logs = await backend.read_tail_logs("l4live-a")
        assert len(logs.splitlines()) <= LOG_TAIL_LINES
        # The launch-time override keeps session-telemetry-otel from failing.
        assert "ValidationError" not in logs
        token = extract_launch_token(logs)
        assert token, "no launch token in the container log"

        async with httpx.AsyncClient(trust_env=False, timeout=5, follow_redirects=False) as http:
            handshake = await http.get(f"{alice.base_url}/", params={"token": token})
            assert handshake.status_code == 303
            names = [name for name in handshake.cookies if name.startswith("dsh-auth-")]
            assert names, "the handshake minted no dsh-auth-* cookie"
            http.cookies.update(handshake.cookies)
            page = await http.get(f"{alice.base_url}/")
            assert page.status_code == 200
            assert b"<html" in page.content.lower()
    finally:
        await backend.aclose()


async def test_stop_and_remove_keep_the_personal_volume_across_shells(live: LiveRig) -> None:
    backend = _backend(live)
    try:
        name = container_name("l4live-a")
        first = await backend.ensure_running("l4live-a", role="default", spec=live.spec)
        shell_id = live.client.containers.get(name).id
        _exec(live.client, "l4live-a", "sh", "-c", "echo kept > /home/node/.dsh/marker.txt")

        await backend.stop("l4live-a")
        assert await backend.get_endpoint("l4live-a") is None
        assert live.client.volumes.get(volume_name("l4live-a")).name == volume_name("l4live-a")

        # Warm wake: the same shell is started again, on a new random port.
        started = time.monotonic()
        warm = await backend.ensure_running("l4live-a", role="default", spec=live.spec)
        warm_seconds = time.monotonic() - started
        assert live.client.containers.get(name).id == shell_id
        assert warm.port != first.port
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
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            assert (await http.get(f"{fresh.base_url}/favicon.svg")).status_code == 200
        print(f"\n[live] warm wake {warm_seconds:.2f}s, rebuild after remove {rebuilt_seconds:.2f}s")
    finally:
        await backend.aclose()


# --- docker_network mode (Ubuntu production): dial by container name --------------


class InNetworkCurl:
    """Readiness and raw HTTP probes from a throwaway container on the network.

    Docker Desktop cannot route from the host into a user-defined network, so
    ``curl`` running next to the user container stands in for the gateway's own
    ``GET /favicon.svg`` (on a Linux host that default probe reaches the
    container directly).
    """

    def __init__(self, client: docker.DockerClient) -> None:
        self._client = client
        self.probes = 0

    async def __call__(self, endpoint: Endpoint) -> bool:
        status, _ = await self.curl(
            "-fsS", "-m", "5", "-o", "/dev/null", f"{endpoint.base_url}/favicon.svg"
        )
        return status == 0

    async def curl(self, *args: str) -> tuple[int, bytes]:
        self.probes += 1
        return await asyncio.to_thread(self._curl, args)

    def _curl(self, args: tuple[str, ...]) -> tuple[int, bytes]:
        container = self._client.containers.create(
            IMAGE,
            list(args),
            network=NETWORK,
            entrypoint=["curl"],
            labels={"managed-by": "openharness-l4live-prober"},
        )
        try:
            container.start()
            status = container.wait(timeout=30).get("StatusCode", -1)
            return status, container.logs(stdout=True, stderr=False)
        finally:
            # v=True drops the anonymous /home/node/.dsh volume this image declares.
            container.remove(force=True, v=True)


async def test_docker_network_mode_dials_by_name_and_trusts_it_for_websockets(
    live: LiveRig,
) -> None:
    """DSH trusts its own IP but not its own name; the launch env must add the name.

    The IP changes on every restart, so the gateway dials by name and the
    WebSocket channel handshakes with ``Host: dsh-user-<uid>:3080``.
    """
    live.client.networks.create(NETWORK, labels={"managed-by": "openharness-l4live"})
    prober = InNetworkCurl(live.client)
    backend = _backend(
        live, readiness=prober, runtime_network_mode="docker_network", docker_network=NETWORK
    )
    try:
        started = time.monotonic()
        endpoint = await backend.ensure_running("l4live-n", role="default", spec=live.spec)
        cold = time.monotonic() - started
        assert endpoint == Endpoint(host="dsh-user-l4live-n", port=CONTAINER_PORT)

        network_settings = live.client.containers.get(container_name("l4live-n")).attrs[
            "NetworkSettings"
        ]
        assert NETWORK in network_settings["Networks"]
        # Nothing is published: the container is only reachable on the network.
        assert not network_settings["Ports"].get(f"{CONTAINER_PORT}/tcp")
        assert _environment(live.client, "l4live-n")["DSH_TRUSTED_HOSTS"] == "dsh-user-l4live-n"

        # From inside the network, by container name: ready, handshake, WebSocket.
        status, _ = await prober.curl(
            "-fsS", "-m", "5", "-o", "/dev/null", f"{endpoint.base_url}/favicon.svg"
        )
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
        print(f"\n[live] docker_network cold start: {cold:.2f}s over {prober.probes} in-network probes")
    finally:
        await backend.aclose()
