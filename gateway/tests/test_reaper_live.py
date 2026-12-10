"""Layer-7 live test against a real engine and the locked DSH image (opt-in).

Not part of the default run: it starts real containers from the locked image.
Enable with ``OPENHARNESS_LIVE_DOCKER=1``; it skips itself when the engine or
the image is absent (run with ``-rs`` to see a skip's reason)::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_reaper_live.py -s -v -rs

过关标准: the real ``POST /api/session/list`` answers through the gateway's
own handshake; an idle container is put to sleep with its volume intact and
wakes with its data; a restarted gateway adopts the containers it finds; the
probe reaches DSH by container name on a Docker network, as production dials.

The reaper, the probe and the handshake cache are the gateway's own objects,
assembled in this process so that the clock can be moved by hand instead of
waiting half an hour; only the wire to a shell is not the gateway's. A process
on this host cannot open a connection into the Docker network, so
``tests/_live_stack.ShellRelays`` carries each request through a relay
container — with the request itself, the dialled name and the ``Host``, exactly
what the gateway sends. The last test runs the gateway's probe next to the
shell with no relay at all, as the reference the others are measured against.
The backend looks at this module's shells only (``OwnShells``): a real stack
may be running on the same engine, and a reaper built here must not retire it.
Everything it creates is named ``l7live-*`` or ``dsh-user-l7live-*`` and
removed afterwards.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import docker
import httpx
import pytest
from docker.errors import NotFound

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
    Endpoint,
    InMemoryStateStore,
    container_name,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend
from app.runtime.reaper import Reaper
from app.runtime.token_extractor import extract_launch_token
from tests._live_stack import DSH_IMAGE as IMAGE
from tests._live_stack import (
    GATEWAY_IMAGE,
    OwnShells,
    REPO_ROOT,
    ShellRelays,
    cleanup,
    connect_engine,
    exec_in,
    in_network,
    live_mark,
    readiness_in_network,
    require_images,
)

pytestmark = live_mark

PREFIX = "l7live"
NETWORK = f"{PREFIX}-open"
LABELS = {"managed-by": f"openharness-{PREFIX}"}
USER = "l7live-a"
USER_IN_NETWORK = "l7live-n"
SUBKEY = "sk-live-test-dummy"
GATEWAY_SECRET = b"l7live-unit-test-secret-0123456789abcdef"
# The production-like shape: HTTPS in front, so DSH gets a public URL and a
# trusted host and the probe presents the ``https`` scheme.
PUBLIC_ORIGIN = "https://portal.local:8443"
MARKER = "/home/node/.dsh/marker.txt"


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
    relays: ShellRelays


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


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveRig]:
    client = connect_engine()
    require_images(client, IMAGE, GATEWAY_IMAGE)
    presets = REPO_ROOT / "data" / "presets"
    if not (presets / "default" / "preset.yaml").is_file():
        pytest.skip("data/presets/default/preset.yaml is missing")
    workdir = tmp_path_factory.mktemp("l7-live")
    # The real role preset, rendered exactly as Layer 3 hands it to Layer 4.
    spec = PresetInjector(PresetManager(presets), workdir / "rendered").render("default")
    cleanup(client, PREFIX)
    client.networks.create(NETWORK, labels=LABELS)
    relays = ShellRelays(client, NETWORK, LABELS, PREFIX)
    for user_id in (USER, USER_IN_NETWORK):  # started here, not inside a timed request
        relays.ensure(container_name(user_id))
    yield LiveRig(client=client, workdir=workdir, spec=spec, relays=relays)
    cleanup(client, PREFIX)
    client.close()


def _settings(live: LiveRig, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": live.workdir,
        # This module's own network, never the name a real deployment uses.
        "docker_network": NETWORK,
        "allow_insecure_cookies": True,
        "container_start_timeout_seconds": 120,
        "public_origin": PUBLIC_ORIGIN,
        "_env_file": None,
    }
    values.update(overrides)
    return Settings(**values)


def _backend(live: LiveRig, **overrides: Any) -> DockerBackend:
    # Only this module's own shells: a real stack may be running on this engine.
    return OwnShells(
        _settings(live, **overrides),
        user_prefix=f"{PREFIX}-",
        readiness=readiness_in_network(live.client, NETWORK, LABELS),
        secrets=lambda _name: SUBKEY,
        gateway_secret=GATEWAY_SECRET,
    )


def _process(backend: DockerBackend, live: LiveRig, **overrides: Any) -> Process:
    """A gateway process as ``create_app`` builds it, minus FastAPI and the database."""
    clock = Clock()
    store = InMemoryStateStore(clock=clock)
    # Both the handshake and the probe ask through this one client: the probe
    # would otherwise make a client of its own that cannot reach a shell.
    handshake_http = live.relays.client(follow_redirects=False)
    probe = SessionProbe(
        HandshakeManager(backend, handshake_http),
        proto="https",
        timeout=PROBE_TIMEOUT_SECONDS,
        client=handshake_http,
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


# --- the reaper against real shells, assembled in this process ------------------


async def test_the_real_probe_reads_session_list_through_the_gateway_handshake(
    live: LiveRig,
) -> None:
    backend = _backend(live)
    gateway = _process(backend, live)
    try:
        endpoint = await backend.ensure_running(USER, role="default", spec=live.spec)

        # Before the launch handshake DSH answers 401 to a request without a cookie.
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

        # What DSH demands of a request to its API, in one table (measured
        # 2026-12-10). The cookie is the credential on every request: a request
        # that carries none is refused, before the handshake and after it alike.
        as_json = {"Content-Type": "application/json"}
        async with live.relays.client(follow_redirects=False) as stranger:
            after = await stranger.post(
                f"{endpoint.base_url}{SESSION_LIST_PATH}", content=SESSION_LIST_BODY, headers=as_json
            )
            assert after.status_code == 401

        # How "no cookie needed once the handshake has activated the server"
        # (PIT-005's first reading) came about: a client that dials one address
        # for the handshake and the same address again gets 200 the second time,
        # because its jar holds the handshake's cookie for that address and
        # attaches it. That request did carry a cookie; only the test did not know.
        token = extract_launch_token(await backend.read_tail_logs(USER))
        assert token
        port = await live.relays.port(container_name(USER))
        dial = f"http://127.0.0.1:{port}"
        by_name = {"Host": endpoint.authority}
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as dialer:
            handshake = await dialer.get(
                f"{dial}/",
                params={"token": token},
                headers={**by_name, "X-Forwarded-Proto": "https"},
            )
            assert handshake.status_code == 303
            via_jar = await dialer.post(
                f"{dial}{SESSION_LIST_PATH}", content=SESSION_LIST_BODY, headers={**by_name, **as_json}
            )
            assert via_jar.status_code == 200
            assert via_jar.request.headers.get("cookie")
            assert parse_session_list(via_jar.json()) is True
            # Only a wrong cookie is refused; a cookie for another authority is no cookie here.
            wrong = await dialer.post(
                f"{dial}{SESSION_LIST_PATH}",
                content=SESSION_LIST_BODY,
                headers={**by_name, **as_json, "Cookie": "dsh-auth-sid=garbage"},
            )
            assert wrong.status_code == 401
            elsewhere = await dialer.post(
                f"{dial}{SESSION_LIST_PATH}",
                content=SESSION_LIST_BODY,
                headers={**as_json, "Host": "portal.local:8443", "Cookie": via_jar.request.headers["cookie"]},
            )
            assert elsewhere.status_code == 401
            # Auth first, then the body: without the JSON content type it is 415.
            unparsed = await dialer.post(f"{dial}{SESSION_LIST_PATH}", content=SESSION_LIST_BODY, headers=by_name)
            assert unparsed.status_code == 415
        print(
            f"\n[live] session/list probe by container name, from this host through a relay: first "
            f"{with_handshake:.2f}s (log read + handshake + POST), cached cookie {cached * 1000:.0f}ms. "
            f"DSH: no cookie -> {before.status_code} before and {after.status_code} after the handshake, "
            f"the cookie -> {via_jar.status_code}, wrong cookie -> {wrong.status_code}, the cookie under "
            f"another Host -> {elsewhere.status_code}, no JSON content type -> {unparsed.status_code}; "
            f"idle envelope {via_jar.text[:110]}"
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
        exec_in(live.client, USER, "sh", "-c", f"echo kept > {MARKER}")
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
        assert exec_in(live.client, USER, "cat", MARKER) == b"kept"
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
        exec_in(live.client, USER, "sh", "-c", f"echo kept > {MARKER}")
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
        assert exec_in(live.client, USER, "cat", MARKER) == b"kept"
        assert await gateway.probe.probe(USER, fresh) is True
        print("\n[live] shell removed past grace period, volume kept, rebuild kept the data")
    finally:
        await gateway.aclose()
        await backend.aclose()


# --- the probe from where the gateway runs: on the network, by name -------------


async def test_the_probe_reaches_dsh_by_container_name_on_a_docker_network(
    live: LiveRig,
) -> None:
    """The gateway dials ``dsh-user-<uid>:3080``; DSH trusts that name only because the launch added it.

    No relay here: the gateway's own handshake and probe run in a throwaway
    container next to the shell, which is where they run in production.
    """
    backend = _backend(live)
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
        code, output = await in_network(
            live.client,
            NETWORK,
            LABELS,
            _IN_NETWORK_PROBE,
            name,
            USER_IN_NETWORK,
            mounts={str(live.workdir): {"bind": "/evidence", "mode": "ro"}},
            environment={"DSH_LOGS": "/evidence/dsh-logs.txt", "DSH_PROTO": "https"},
        )
        assert code == 0, output
        assert "verdict=True" in output
        print(f"\n[live] cold start {cold:.2f}s; in-network probe, no relay: {output.strip()}")
    finally:
        await backend.aclose()
