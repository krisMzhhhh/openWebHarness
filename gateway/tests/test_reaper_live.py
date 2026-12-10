"""Layer-7 live test against a real engine and the locked DSH image (opt-in).

Not part of the default run: it starts real containers from the locked image.
Enable with ``OPENHARNESS_LIVE_DOCKER=1``; it skips itself when the engine or
the image is absent::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_reaper_live.py -s -v

过关标准: the real ``POST /api/session/list`` answers through the gateway's
own handshake; an idle container is put to sleep with its volume intact and
wakes with its data; a restarted gateway adopts the containers it finds; the
probe reaches DSH by container name on a Docker network, as production dials.
Everything it creates is named ``l7live-*`` and removed afterwards.

Parked, not deleted: see ``PARKED_IN_PROCESS`` in ``tests/_live_stack.py``.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import docker
import httpx
import pytest
from docker.errors import DockerException, ImageNotFound, NotFound

from app.config import Settings
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.proxy.handshake import HandshakeManager
from app.runtime.activity import (
    PROBE_TIMEOUT_SECONDS,
    SESSION_LIST_BODY,
    SESSION_LIST_PATH,
    ActivityTracker,
    SessionProbe,
    parse_session_list,
)
from app.runtime.base import (
    CONTAINER_PORT,
    MANAGED_BY,
    Endpoint,
    InMemoryStateStore,
    container_name,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend
from app.runtime.reaper import Reaper
from tests._live_stack import DSH_IMAGE as IMAGE
from tests._live_stack import exec_in as _exec
from tests._live_stack import is_ours as _is_ours
from tests._live_stack import PARKED_IN_PROCESS, live_mark

pytestmark = [live_mark, pytest.mark.skip(reason=PARKED_IN_PROCESS)]

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_DIR = REPO_ROOT / "gateway"
GATEWAY_IMAGE = "openharness-gateway:dev"
NETWORK = "openharness-l7live"
PROBER_LABEL = "openharness-l7live-prober"
USER = "l7live-a"
USER_IN_NETWORK = "l7live-n"
SUBKEY = "sk-live-test-dummy"
# The production-like shape: HTTPS in front, so DSH gets a public URL and a
# trusted host and the probe presents the ``https`` scheme.
PUBLIC_ORIGIN = "https://portal.local:8443"
MARKER = "/home/node/.dsh/marker.txt"


# --- snippets run inside a throwaway container on the gateway image -----------


# Docker Desktop cannot route from the host into a user-defined network, so the
# favicon poll runs next to the user container (as in the layer-4 live test).
_FAVICON_WAIT = """
import asyncio, sys, time
import httpx

async def main():
    name = sys.argv[1]
    async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
        deadline = time.monotonic() + 90
        while True:
            try:
                if (await http.get(f"http://{name}:3080/favicon.svg")).status_code == 200:
                    return 0
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                return 1
            await asyncio.sleep(0.2)

sys.exit(asyncio.run(main()))
"""

# The gateway's own ``SessionProbe`` and ``HandshakeManager``, run where the
# gateway runs in production: on the Docker network, dialling by container name.
_IN_NETWORK_PROBE = """
import asyncio, os, sys, time
import httpx

from app.proxy.handshake import HandshakeManager
from app.runtime.activity import SessionProbe
from app.runtime.base import Endpoint, RuntimeBackend


class LogsOnly(RuntimeBackend):
    # Everything the handshake needs from a backend, and nothing else.
    async def read_tail_logs(self, user_id, lines=2000):
        with open(os.environ["DSH_LOGS"], encoding="utf-8", errors="replace") as source:
            return source.read()

    async def ensure_running(self, user_id, *, role, spec):
        raise NotImplementedError

    async def get_endpoint(self, user_id):
        raise NotImplementedError

    async def get_ready_endpoint(self, user_id):
        raise NotImplementedError

    async def stop(self, user_id):
        raise NotImplementedError

    async def remove(self, user_id):
        raise NotImplementedError

    async def list_managed(self):
        raise NotImplementedError

    async def ping(self):
        raise NotImplementedError


async def main():
    name, user_id = sys.argv[1], sys.argv[2]
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10) as http:
        probe = SessionProbe(HandshakeManager(LogsOnly(), http), proto=os.environ["DSH_PROTO"])
        started = time.monotonic()
        verdict = await probe.probe(user_id, Endpoint(name, 3080))
        print(f"verdict={verdict} seconds={time.monotonic() - started:.3f}")
        return 0 if verdict is True else 1


sys.exit(asyncio.run(main()))
"""


@dataclass
class LiveRig:
    client: docker.DockerClient
    workdir: Path
    spec: Any  # ContainerLaunchSpec rendered from data/presets/default


class Clock:
    """The hand-moved clock of one gateway process. Starts at the real now, because
    Docker stamps ``FinishedAt`` with the real clock and the reaper ages shells against it."""

    def __init__(self) -> None:
        self._now = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, **delta: int) -> None:
        self._now += timedelta(**delta)


@dataclass
class Process:
    """One gateway process: its own clock, activity state, cookie cache, probe and reaper."""

    clock: Clock
    store: InMemoryStateStore
    probe: SessionProbe
    reaper: Reaper
    handshake_http: httpx.AsyncClient

    async def aclose(self) -> None:
        await self.probe.aclose()
        await self.handshake_http.aclose()


def _cleanup(client: docker.DockerClient) -> None:
    """Remove only what this module names: its own containers, volumes, network and probers."""
    for user_id in (USER, USER_IN_NETWORK):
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
    probers = client.containers.list(all=True, filters={"label": f"managed-by={PROBER_LABEL}"})
    for container in probers:
        container.remove(force=True, v=True)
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
    workdir = tmp_path_factory.mktemp("l7-live")
    spec = PresetInjector(PresetManager(presets), workdir / "rendered").render("default")
    _cleanup(client)
    yield LiveRig(client=client, workdir=workdir, spec=spec)
    _cleanup(client)
    client.close()


def _settings(live: LiveRig, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": live.workdir,
        "allow_insecure_cookies": True,
        "container_start_timeout_seconds": 120,
        "public_origin": PUBLIC_ORIGIN,
        "_env_file": None,
    }
    values.update(overrides)
    return Settings(**values)


def _backend(live: LiveRig, **overrides: Any) -> DockerBackend:
    return DockerBackend(_settings(live, **overrides), secrets=lambda _name: SUBKEY)


def _process(backend: DockerBackend, live: LiveRig, **overrides: Any) -> Process:
    """A gateway process as ``create_app`` builds it, minus FastAPI and the database."""
    clock = Clock()
    store = InMemoryStateStore(clock=clock)
    handshake_http = httpx.AsyncClient(trust_env=False, follow_redirects=False)
    probe = SessionProbe(
        HandshakeManager(backend, handshake_http), proto="https", timeout=PROBE_TIMEOUT_SECONDS
    )
    tracker = ActivityTracker(store, probe, clock=clock)
    return Process(
        clock=clock,
        store=store,
        probe=probe,
        # No audit store here: the offline tests cover the rows it writes.
        reaper=Reaper(backend, tracker, _settings(live, **overrides)),
        handshake_http=handshake_http,
    )


def _run_prober(
    client: docker.DockerClient,
    script: str,
    *args: str,
    mounts: dict[str, dict[str, str]] | None = None,
    environment: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Run a snippet in a throwaway container on the gateway image and the test network.

    The current gateway source is mounted read-only and put first on
    ``PYTHONPATH``, so the code under test is the working tree, not whatever
    the image was built with. The working directory is that same tree: with
    ``python -c`` the current directory precedes ``PYTHONPATH``, and the
    image's own ``/app/gateway`` holds the source as it was at build time.
    """
    container = client.containers.create(
        GATEWAY_IMAGE,
        ["python", "-c", script, *args],
        name=f"l7live-prober-{uuid4().hex[:8]}",
        network=NETWORK,
        labels={"managed-by": PROBER_LABEL},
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
        result = container.wait(timeout=150)
        output = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
        return int(result.get("StatusCode", -1)), output
    finally:
        # v=True only drops anonymous volumes; none of these is a user's.
        container.remove(force=True, v=True)


# --- the reaper against real shells, assembled in this process ------------------


async def test_the_real_probe_reads_session_list_through_the_gateway_handshake(
    live: LiveRig,
) -> None:
    backend = _backend(live)
    gateway = _process(backend, live)
    try:
        endpoint = await backend.ensure_running(USER, role="default", spec=live.spec)

        # Before the launch handshake DSH answers 401 to everything but its favicon.
        before = await gateway.handshake_http.post(
            f"{endpoint.base_url}{SESSION_LIST_PATH}", content=SESSION_LIST_BODY
        )
        assert before.status_code == 401

        started = time.monotonic()
        assert await gateway.probe.probe(USER, endpoint) is True
        with_handshake = time.monotonic() - started
        started = time.monotonic()
        assert await gateway.probe.probe(USER, endpoint) is True
        cached = time.monotonic() - started

        # Measured on this image: once the launch handshake has run, a request
        # without any cookie passes and only a wrong cookie is refused. The
        # port is the boundary, not the cookie (see the DSH proxy contract).
        # (Without the JSON content type DSH answers 415 instead: auth first,
        # then the body check.)
        as_json = {"Content-Type": "application/json"}
        bare = await gateway.handshake_http.post(
            f"{endpoint.base_url}{SESSION_LIST_PATH}",
            content=SESSION_LIST_BODY,
            headers=as_json,
        )
        assert bare.status_code == 200
        assert parse_session_list(bare.json()) is True
        wrong = await gateway.handshake_http.post(
            f"{endpoint.base_url}{SESSION_LIST_PATH}",
            content=SESSION_LIST_BODY,
            headers={**as_json, "Cookie": "dsh-auth-sid=garbage"},
        )
        assert wrong.status_code == 401
        unparsed = await gateway.handshake_http.post(
            f"{endpoint.base_url}{SESSION_LIST_PATH}", content=SESSION_LIST_BODY
        )
        assert unparsed.status_code == 415
        print(
            f"\n[live] session/list probe by container name: first "
            f"{with_handshake:.2f}s (log read + handshake + POST), cached cookie "
            f"{cached * 1000:.0f}ms; idle envelope {bare.text[:110]}"
        )
    finally:
        await gateway.aclose()
        await backend.aclose()


async def test_an_idle_container_sleeps_keeps_its_volume_and_wakes_with_its_data(
    live: LiveRig,
) -> None:
    backend = _backend(live)
    gateway = _process(backend, live)
    try:
        await backend.ensure_running(USER, role="default", spec=live.spec)
        # The test may exec into the container; the gateway never does.
        _exec(live.client, USER, "sh", "-c", f"echo kept > {MARKER}")
        await gateway.store.touch(USER)
        gateway.clock.advance(minutes=31)

        report = await gateway.reaper.sweep()
        assert report.stopped == [USER]
        assert report.errors == 0
        assert await backend.get_endpoint(USER) is None
        attrs = live.client.containers.get(container_name(USER)).attrs
        assert attrs["State"]["Status"] == "exited"
        assert live.client.volumes.get(volume_name(USER)).name == volume_name(USER)

        # Still inside the grace period: the shell stays.
        gateway.clock.advance(minutes=5)
        assert (await gateway.reaper.sweep()).removed == []

        # The user comes back: a warm wake on the very same volume.
        started = time.monotonic()
        again = await backend.ensure_running(USER, role="default", spec=live.spec)
        warm = time.monotonic() - started
        assert _exec(live.client, USER, "cat", MARKER) == b"kept"
        # A new launch token since the restart: the probe dropped the stale
        # cookie when the container was put to sleep, so it handshakes afresh.
        assert await gateway.probe.probe(USER, again) is True
        print(f"\n[live] warm wake after reaper sleep {warm:.2f}s, volume data intact")
    finally:
        await gateway.aclose()
        await backend.aclose()


async def test_a_restarted_gateway_adopts_what_it_finds_and_retires_it_one_window_later(
    live: LiveRig,
) -> None:
    backend = _backend(live)
    previous = _process(backend, live)
    try:
        await backend.ensure_running(USER, role="default", spec=live.spec)
        await previous.store.touch(USER)

        # The gateway process restarts: same engine, a brand-new in-memory state.
        await previous.aclose()
        restarted = _process(backend, live)
        try:
            assert await restarted.store.last_active(USER) is None
            assert await restarted.reaper.reconcile() == 1
            # Adopted a moment ago: it gets a full idle window, never an immediate stop.
            assert (await restarted.reaper.sweep()).stopped == []
            restarted.clock.advance(minutes=31)
            report = await restarted.reaper.sweep()
            assert report.stopped == [USER]
            assert live.client.containers.get(container_name(USER)).attrs["State"][
                "Status"
            ] == "exited"
            print("\n[live] restart reconcile adopted 1 container, retired one window later")
        finally:
            await restarted.aclose()
    finally:
        await previous.aclose()
        await backend.aclose()


async def test_a_stopped_shell_is_removed_after_the_grace_period_and_the_volume_survives(
    live: LiveRig,
) -> None:
    backend = _backend(live, stopped_remove_hours=1)
    gateway = _process(backend, live, stopped_remove_hours=1)
    try:
        await backend.ensure_running(USER, role="default", spec=live.spec)
        _exec(live.client, USER, "sh", "-c", f"echo kept > {MARKER}")
        await backend.stop(USER)

        # Docker stamps FinishedAt with the real clock; move the reaper past it.
        gateway.clock.advance(hours=1, minutes=5)
        report = await gateway.reaper.sweep()
        assert report.removed == [USER]
        assert report.errors == 0
        with pytest.raises(NotFound):
            live.client.containers.get(container_name(USER))
        assert live.client.volumes.get(volume_name(USER)).name == volume_name(USER)

        # Back from a wiped shell: a brand-new container on the very same volume.
        fresh = await backend.ensure_running(USER, role="default", spec=live.spec)
        assert _exec(live.client, USER, "cat", MARKER) == b"kept"
        assert await gateway.probe.probe(USER, fresh) is True
        print("\n[live] shell removed past grace period, volume kept, rebuild kept the data")
    finally:
        await gateway.aclose()
        await backend.aclose()


# --- the probe from where the gateway runs: on the network, by name -------------


async def test_the_probe_reaches_dsh_by_container_name_on_a_docker_network(
    live: LiveRig,
) -> None:
    """The gateway dials ``dsh-user-<uid>:3080``; DSH trusts that name only because the launch added it."""
    try:
        live.client.images.get(GATEWAY_IMAGE)
    except ImageNotFound:
        pytest.skip(f"{GATEWAY_IMAGE} is not built (see docker/gateway/Dockerfile)")
    live.client.networks.create(NETWORK, labels={"managed-by": PROBER_LABEL})

    async def ready_in_network(endpoint: Endpoint) -> bool:
        code, output = await asyncio.to_thread(
            _run_prober, live.client, _FAVICON_WAIT, endpoint.host
        )
        assert code == 0, output
        return True

    backend = DockerBackend(
        _settings(live, docker_network=NETWORK),
        readiness=ready_in_network,
        secrets=lambda _name: SUBKEY,
    )
    try:
        name = container_name(USER_IN_NETWORK)
        started = time.monotonic()
        endpoint = await backend.ensure_running(USER_IN_NETWORK, role="default", spec=live.spec)
        cold = time.monotonic() - started
        assert endpoint == Endpoint(host=name, port=CONTAINER_PORT)
        environment = dict(
            item.split("=", 1)
            for item in live.client.containers.get(name).attrs["Config"]["Env"]
        )
        assert environment["DSH_PUBLIC_URL"] == f"{PUBLIC_ORIGIN}/u/{USER_IN_NETWORK}/"
        assert environment["DSH_TRUSTED_HOSTS"] == f"portal.local:8443,{name}"

        logs = live.workdir / "dsh-logs.txt"
        logs.write_text(await backend.read_tail_logs(USER_IN_NETWORK), encoding="utf-8")
        code, output = await asyncio.to_thread(
            _run_prober,
            live.client,
            _IN_NETWORK_PROBE,
            name,
            USER_IN_NETWORK,
            mounts={str(live.workdir): {"bind": "/evidence", "mode": "ro"}},
            environment={"DSH_LOGS": "/evidence/dsh-logs.txt", "DSH_PROTO": "https"},
        )
        assert code == 0, output
        assert "verdict=True" in output
        print(f"\n[live] cold start {cold:.2f}s; in-network probe: {output.strip()}")
    finally:
        await backend.aclose()
