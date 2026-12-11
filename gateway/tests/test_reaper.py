"""Layer-7 acceptance: Fail-Closed ``session/list`` probe, idle sleep, shell removal, reconcile.

过关标准 (dev order): 探测超时不休眠, 探测 ``running: true`` 不休眠, 空闲自动
``stop``, 停机超期 ``rm`` 保卷, 重启对账零僵尸. Everything here runs against an
in-memory runtime and a mocked DSH; the real engine is covered by
``tests/test_reaper_live.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._identity_fixtures import account_fields, id_number_for
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.audit import AuditStore, record_audit
from app.auth.base import AuthProvider, UserIdentity
from app.config import Settings
from app.db.database import Database, as_utc
from app.db.models import AuditLog, ContainerRun
from app.main import create_app
from app.presets.schemas import ContainerLaunchSpec
from app.runtime.activity import (
    PROBE_TIMEOUT_SECONDS,
    SESSION_LIST_BODY,
    SESSION_LIST_PATH,
    ActivityTracker,
    IdleVerdict,
    SessionProbe,
    parse_session_list,
)
from app.runtime.base import (
    DockerUnavailableError,
    Endpoint,
    InMemoryStateStore,
    ManagedContainer,
    RuntimeBackend,
)
from app.runtime.duration import RunDurationStore
from app.runtime.reaper import Reaper, SweepReport

GATEWAY_DIR = Path(__file__).resolve().parents[1]
SEED_PRESETS = GATEWAY_DIR.parents[0] / "data" / "presets"
START = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
ENDPOINT = Endpoint("127.0.0.1", 3080)
ORIGIN = {"origin": "http://testserver"}
ADMIN_PASSWORD = "admin-secret-1"
BOB_PASSWORD = "bob-secret-1"
REAPER_LOGGER = "app.runtime.reaper"

ADMIN_PATHS = (
    "/api/admin/overview",
    "/api/admin/audit",
    "/api/admin/audit/actions",
    "/api/admin/users",
    "/api/admin/roles",
)


# --- doubles -------------------------------------------------------------------


class Clock:
    """One clock for the store, the tracker and the reaper, moved by hand."""

    def __init__(self) -> None:
        self._now = START

    def now(self) -> datetime:
        return self._now

    def __call__(self) -> datetime:
        return self._now

    def advance(self, **delta: int) -> None:
        self._now += timedelta(**delta)


class FakeRuntime(RuntimeBackend):
    """An in-memory engine. Only what the reaper is allowed to call works here."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self.containers: dict[str, ManagedContainer] = {}
        self.calls: list[tuple[str, str]] = []
        self.list_error: Exception | None = None
        self.stop_errors: dict[str, Exception] = {}
        # For the launch-path tests: runs inside ``ensure_running``.
        self.on_launch: Callable[[], Awaitable[None]] | None = None

    def add(
        self, user_id: str, *, state: str = "running", age: timedelta = timedelta(0)
    ) -> ManagedContainer:
        stamp = self._clock() - age
        container = ManagedContainer(
            user_id=user_id,
            name=f"dsh-user-{user_id}",
            container_id=(user_id * 8)[:64],
            state=state,
            image="openharness-dsh:test",
            role="default",
            created_at=stamp,
            # Only a shell that has run has a FinishedAt; ``created`` never did.
            finished_at=stamp if state in {"exited", "dead"} else None,
            exit_code=0,
        )
        self.containers[user_id] = container
        return container

    def state(self, user_id: str) -> str | None:
        container = self.containers.get(user_id)
        return container.state if container is not None else None

    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        self.calls.append(("ensure", user_id))
        if self.on_launch is not None:
            await self.on_launch()
        self.add(user_id)
        return ENDPOINT

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        self.calls.append(("endpoint", user_id))
        return ENDPOINT if self.state(user_id) == "running" else None

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        return await self.get_endpoint(user_id)

    async def read_tail_logs(self, user_id: str, lines: int = 2000) -> str:
        raise AssertionError("the reaper must never read container logs")

    async def stop(self, user_id: str) -> None:
        self.calls.append(("stop", user_id))
        error = self.stop_errors.get(user_id)
        if error is not None:
            raise error
        if user_id in self.containers:
            self.containers[user_id] = replace(
                self.containers[user_id], state="exited", finished_at=self._clock()
            )

    async def remove(self, user_id: str) -> None:
        self.calls.append(("remove", user_id))
        self.containers.pop(user_id, None)

    async def list_managed(self) -> list[ManagedContainer]:
        self.calls.append(("list", "*"))
        if self.list_error is not None:
            raise self.list_error
        return list(self.containers.values())

    async def ping(self) -> None:
        return None


class FakeCookies:
    """Stands in for ``HandshakeManager``: records what the probe asks of it."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str, str]] = []
        self.invalidated: list[str] = []
        self.invalidated_entries: list[tuple[str, str, str, str]] = []
        self.failure: Exception | None = None
        self.hangs = False

    async def get_cookie(
        self,
        user_id: str,
        endpoint: Endpoint,
        authority_host: str,
        proto: str,
        *,
        stale_cookie: str | None = None,
    ) -> str:
        self.requests.append((user_id, endpoint.authority, authority_host, proto))
        if self.hangs:
            await asyncio.sleep(30)
        if self.failure is not None:
            raise self.failure
        return "dsh-auth-sid=unit-test-cookie"

    def invalidate_entry(
        self, user_id: str, dial_authority: str, authority_host: str, proto: str
    ) -> None:
        self.invalidated_entries.append((user_id, dial_authority, authority_host, proto))

    def invalidate(self, user_id: str) -> None:
        self.invalidated.append(user_id)


def envelope(*sessions: dict[str, object], ok: bool = True) -> dict[str, object]:
    """The ``session/list`` envelope as measured on dsh-v0.2.2-rc.5."""
    return {
        "type": "server-response",
        "rpcId": "openharness-probe",
        "result": {"ok": ok, "value": {"items": list(sessions)}},
    }


SESSION = {
    "sessionId": "s1",
    "running": False,
    "updatedAt": "2026-12-05T08:00:00.000Z",
    "cwd": "/home/node/.dsh/workspace",
}

# A MockTransport handler: returns an ``httpx.Response``, or an awaitable of one.
Handler = Callable[[httpx.Request], Any]


def idle(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=envelope())


def idle_with_a_session(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=envelope(SESSION))


def busy(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=envelope({**SESSION, "running": True}))


async def hanging(_request: httpx.Request) -> httpx.Response:
    await asyncio.sleep(30)
    return httpx.Response(200, json=envelope())


def refused(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=_request)


class Dsh:
    """A mocked DSH: records every probe it receives and answers as told."""

    def __init__(self, answer: Handler = idle) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: Handler = answer

    def __call__(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        return self.answer(request)


class AdminWithoutAccounts(AuthProvider):
    """An SSO-style provider: it authenticates admins but cannot manage accounts."""

    def __init__(self) -> None:
        self.user = UserIdentity("admin", "admin", "default", True)

    async def authenticate(self, id_number: str, password: str) -> UserIdentity | None:
        return self.user if id_number == id_number_for("admin") else None

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        return self.user if user_id == "admin" else None


# --- helpers -------------------------------------------------------------------


def settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "allow_insecure_cookies": True,
        "_env_file": None,
    }
    values.update(overrides)
    return Settings(**values)


async def until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def calls(runtime: FakeRuntime, name: str) -> list[str]:
    return [user for call, user in runtime.calls if call == name]


def two_role_presets(tmp_path: Path) -> Path:
    """``default`` from the seed tree, a copy named ``viewer``, and a broken one."""
    presets = tmp_path / "presets"
    for name in ("default", "viewer"):
        shutil.copytree(SEED_PRESETS / "default", presets / name)
    viewer = presets / "viewer" / "preset.yaml"
    viewer.write_text(
        viewer.read_text(encoding="utf-8").replace("name: default", "name: viewer"),
        encoding="utf-8",
    )
    # A directory that looks like a role but whose preset does not load.
    (presets / "broken").mkdir()
    (presets / "broken" / "preset.yaml").write_text("name: someone-else\n", encoding="utf-8")
    return presets


@dataclass
class Harness:
    clock: Clock
    store: InMemoryStateStore
    runtime: FakeRuntime
    cookies: FakeCookies
    dsh: Dsh
    tracker: ActivityTracker
    reaper: Reaper
    audit: AuditStore
    duration: RunDurationStore
    database: Database

    def calls(self, name: str) -> list[str]:
        return calls(self.runtime, name)

    async def rows(self) -> list[tuple[str | None, str, str | None, str | None]]:
        """Audit rows as ``(actor, action, target, detail)``, oldest first."""
        entries = await self.audit.recent(limit=200)
        return [
            (entry.actor_user_id, entry.action, entry.target, entry.detail)
            for entry in reversed(entries)
        ]


Make = Callable[..., Harness]


@pytest.fixture
async def make(tmp_path: Path, database: Database) -> AsyncIterator[Make]:
    """Builds a reaper harness on one hand-moved clock; closes the probe client afterwards."""
    # No app lifespan runs here, so the schema is this fixture's job.
    await database.create_all()
    made: list[httpx.AsyncClient] = []

    def build(
        *,
        handler: Handler = idle,
        probe_timeout: float = 0.5,
        audit: bool = True,
        interval_seconds: float | None = None,
        **overrides: Any,
    ) -> Harness:
        clock = Clock()
        store = InMemoryStateStore(clock=clock)
        runtime = FakeRuntime(clock)
        cookies = FakeCookies()
        dsh = Dsh(handler)
        client = httpx.AsyncClient(transport=httpx.MockTransport(dsh))
        made.append(client)
        probe = SessionProbe(cookies, timeout=probe_timeout, client=client)
        tracker = ActivityTracker(store, probe, clock=clock)
        duration = RunDurationStore(database, clock=clock)
        return Harness(
            clock=clock,
            store=store,
            runtime=runtime,
            cookies=cookies,
            dsh=dsh,
            tracker=tracker,
            reaper=Reaper(
                runtime,
                tracker,
                settings(tmp_path, **overrides),
                audit=AuditStore(database) if audit else None,
                duration=duration,
                interval_seconds=interval_seconds,
            ),
            audit=AuditStore(database),
            duration=duration,
            database=database,
        )

    yield build
    for client in made:
        await client.aclose()


@dataclass
class AdminApp:
    app: FastAPI
    runtime: FakeRuntime
    store: InMemoryStateStore
    clock: Clock
    dsh: Dsh

    def calls(self, name: str) -> list[str]:
        return calls(self.runtime, name)


Apps = Callable[..., AdminApp]
pytestmark = pytest.mark.usefixtures("named_test_accounts")


@pytest.fixture
async def apps(tmp_path: Path, database: Database) -> AsyncIterator[Apps]:
    """Builds a whole app (real accounts, fake engine, mocked DSH) with an admin to log in as."""
    made: list[httpx.AsyncClient] = []

    def build(
        *,
        handler: Handler = idle,
        auth: AuthProvider | None = None,
        probe_timeout: float = 0.5,
        **overrides: Any,
    ) -> AdminApp:
        clock = Clock()
        store = InMemoryStateStore(clock=clock)
        runtime = FakeRuntime(clock)
        dsh = Dsh(handler)
        client = httpx.AsyncClient(transport=httpx.MockTransport(dsh))
        made.append(client)
        probe = SessionProbe(FakeCookies(), timeout=probe_timeout, client=client)
        values: dict[str, Any] = {
            "presets_dir": two_role_presets(tmp_path),
            "bootstrap_admin_id_number": id_number_for("admin"),
            "bootstrap_admin_password": ADMIN_PASSWORD,
        }
        values.update(overrides)
        app = create_app(
            settings(tmp_path, **values),
            database=database,
            auth=auth,
            runtime=runtime,
            state_store=store,
            session_probe=probe,
            # The tracker's clock must be the store's: that is the rule in
            # production (both are the real clock) and the point of the fake here.
            activity=ActivityTracker(store, probe, clock=clock),
        )
        return AdminApp(app=app, runtime=runtime, store=store, clock=clock, dsh=dsh)

    yield build
    for client in made:
        await client.aclose()


@asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield client


async def try_login(client: AsyncClient, username: str, password: str) -> int:
    response = await client.post(
        "/login", json={"id_number": id_number_for(username), "password": password}, headers=ORIGIN
    )
    return response.status_code


async def login(client: AsyncClient, username: str, password: str) -> None:
    assert await try_login(client, username, password) == 200


async def create(
    client: AsyncClient, username: str, *, password: str, role: str = "default"
) -> httpx.Response:
    return await client.post(
        "/api/admin/users",
        json={**account_fields(username), "password": password, "role": role},
        headers=ORIGIN,
    )


async def patch(client: AsyncClient, user_id: str, changes: dict[str, Any]) -> httpx.Response:
    return await client.patch(f"/api/admin/users/{user_id}", json=changes, headers=ORIGIN)


async def container_rows(audit: AuditStore) -> list[tuple[str | None, str, str | None, str | None]]:
    """``container.*`` audit rows, oldest first, as ``(actor, action, target, detail)``."""
    entries = [
        entry for entry in await audit.recent(limit=200) if entry.action.startswith("container.")
    ]
    return [
        (entry.actor_user_id, entry.action, entry.target, entry.detail)
        for entry in reversed(entries)
    ]


async def runs(database: Database) -> list[ContainerRun]:
    """``container_runs`` rows of the run ledger, oldest first."""
    async with database.session_factory() as session:
        return list(
            (await session.scalars(select(ContainerRun).order_by(ContainerRun.id))).all()
        )


# --- the session/list envelope -------------------------------------------------


@pytest.mark.parametrize(
    "payload, expected",
    [
        # Idle only when every session says so.
        (envelope(), True),
        (envelope(SESSION), True),
        (envelope(SESSION, {**SESSION, "sessionId": "s2"}), True),
        # One running task is busy, wherever it sits in the list.
        (envelope(SESSION, {**SESSION, "running": True}), False),
        (envelope({**SESSION, "running": True}, SESSION), False),
        # ``_request`` omitted: HTTP 200, but ``result.ok`` is false (measured, PIT-002).
        (
            {
                "type": "server-response",
                "rpcId": "openharness-probe",
                "result": {
                    "ok": False,
                    "error": {
                        "code": "gateway/arguments-invalid",
                        "message": 'missing "_request"',
                    },
                },
            },
            None,
        ),
        # Unknown shapes are not idle: the cost of guessing is a killed task.
        (envelope(ok=False), None),
        ({"result": {"ok": "true", "value": {"items": []}}}, None),
        ({"result": {"ok": 1, "value": {"items": []}}}, None),
        ({"result": {"ok": True}}, None),
        ({"result": {"ok": True, "value": {}}}, None),
        ({"result": {"ok": True, "value": {"items": {}}}}, None),
        ({"result": {"ok": True, "value": {"items": [None]}}}, None),
        ({"result": {"ok": True, "value": {"items": [{"sessionId": "s1"}]}}}, None),
        ({"result": {"ok": True, "value": {"items": [{"running": "true"}]}}}, None),
        ({"result": {"ok": True, "value": {"items": [{"running": 0}]}}}, None),
        ({"result": None}, None),
        ({}, None),
        ([], None),
        ("ok", None),
        (None, None),
    ],
)
def test_session_list_is_idle_only_on_an_explicit_negative(
    payload: object, expected: bool | None
) -> None:
    assert parse_session_list(payload) is expected


# --- the probe -----------------------------------------------------------------


@pytest.fixture
async def probes() -> AsyncIterator[Callable[..., SessionProbe]]:
    """Builds probes against a mocked DSH and closes their clients afterwards."""
    made: list[SessionProbe] = []

    def build(
        handler: Handler = idle,
        *,
        cookies: FakeCookies | None = None,
        timeout: float = 1.0,
        proto: str = "http",
    ) -> SessionProbe:
        probe = SessionProbe(
            cookies or FakeCookies(),
            proto=proto,
            timeout=timeout,
            client=httpx.AsyncClient(transport=httpx.MockTransport(Dsh(handler))),
        )
        made.append(probe)
        return probe

    yield build
    for probe in made:
        await probe.aclose()


async def test_the_probe_bounds_one_call_to_the_upstream_default() -> None:
    assert PROBE_TIMEOUT_SECONDS == 5.0
    assert SESSION_LIST_PATH == "/api/session/list"
    probe = SessionProbe(FakeCookies())
    try:
        assert probe.timeout == PROBE_TIMEOUT_SECONDS
        assert probe.proto == "http"
        assert probe.closed is False
    finally:
        await probe.aclose()
    assert probe.closed is True
    with pytest.raises(ValueError):
        SessionProbe(FakeCookies(), timeout=0)


async def test_the_probe_sends_the_documented_rpc_with_the_dial_address_as_host() -> None:
    cookies = FakeCookies()
    dsh = Dsh(idle)
    client = httpx.AsyncClient(transport=httpx.MockTransport(dsh))
    probe = SessionProbe(cookies, proto="https", client=client)
    try:
        assert await probe.probe("alice", ENDPOINT) is True
    finally:
        await client.aclose()

    (request,) = dsh.requests
    assert request.method == "POST"
    assert request.url.path == SESSION_LIST_PATH
    body = json.loads(request.content)
    assert body == json.loads(SESSION_LIST_BODY)
    assert body["type"] == "client-request"
    assert body["method"] == "session/list"
    assert body["payload"] == {"args": {"_request": {}}}
    # DSH binds its cookie to the Host it was issued for; the probe has no
    # browser Host, so both sides use the container's own dial address.
    assert request.headers["host"] == ENDPOINT.authority == "127.0.0.1:3080"
    assert request.headers["x-forwarded-host"] == "127.0.0.1:3080"
    assert request.headers["x-forwarded-proto"] == "https"
    assert request.headers["cookie"] == "dsh-auth-sid=unit-test-cookie"
    assert request.headers["content-type"] == "application/json"
    assert cookies.requests == [("alice", "127.0.0.1:3080", "127.0.0.1:3080", "https")]


async def test_the_probe_reads_idle_and_busy_from_the_envelope(
    probes: Callable[..., SessionProbe],
) -> None:
    assert await probes(idle).probe("alice", ENDPOINT) is True
    assert await probes(idle_with_a_session).probe("alice", ENDPOINT) is True
    assert await probes(busy).probe("alice", ENDPOINT) is False


async def test_the_probe_is_unknown_when_dsh_does_not_answer_in_time(
    probes: Callable[..., SessionProbe],
) -> None:
    probe = probes(hanging, timeout=0.05)
    started = time.monotonic()
    assert await probe.probe("alice", ENDPOINT) is None
    assert time.monotonic() - started < 1


async def test_the_probe_is_unknown_whenever_the_handshake_does_not_finish(
    probes: Callable[..., SessionProbe],
) -> None:
    cookies = FakeCookies()
    cookies.hangs = True
    # The budget covers the cookie handshake too, not just the POST.
    probe = probes(idle, cookies=cookies, timeout=0.05)
    started = time.monotonic()
    assert await probe.probe("alice", ENDPOINT) is None
    assert time.monotonic() - started < 1
    assert cookies.requests == [("alice", "127.0.0.1:3080", "127.0.0.1:3080", "http")]


@pytest.mark.parametrize(
    "answer",
    [
        refused,
        lambda _request: httpx.Response(500, text="boom"),
        lambda _request: httpx.Response(404, text="no such route"),
        lambda _request: httpx.Response(200, text="not json"),
        lambda _request: httpx.Response(200, json=[]),
        lambda _request: httpx.Response(200, json=envelope(ok=False)),
    ],
)
async def test_the_probe_is_unknown_on_errors_and_unreadable_bodies(
    probes: Callable[..., SessionProbe], answer: Handler
) -> None:
    assert await probes(answer).probe("alice", ENDPOINT) is None


async def test_a_stale_cookie_is_dropped_on_401_so_the_next_probe_rehandshakes(
    probes: Callable[..., SessionProbe],
) -> None:
    cookies = FakeCookies()
    unauthorized = probes(lambda _request: httpx.Response(401), cookies=cookies)
    assert await unauthorized.probe("alice", ENDPOINT) is None
    assert cookies.invalidated_entries == [("alice", "127.0.0.1:3080", "127.0.0.1:3080", "http")]
    # Other statuses leave the cookie cache alone.
    forbidden = probes(lambda _request: httpx.Response(403), cookies=cookies)
    assert await forbidden.probe("alice", ENDPOINT) is None
    assert len(cookies.invalidated_entries) == 1


async def test_the_probe_never_leaks_why_the_handshake_failed(
    probes: Callable[..., SessionProbe],
) -> None:
    cookies = FakeCookies()
    cookies.failure = RuntimeError("token=must-not-escape")
    assert await probes(idle, cookies=cookies).probe("alice", ENDPOINT) is None


async def test_forget_drops_every_cookie_of_the_user() -> None:
    cookies = FakeCookies()
    probe = SessionProbe(cookies)
    try:
        probe.forget("alice")
        assert cookies.invalidated == ["alice"]
    finally:
        await probe.aclose()


# --- the activity tracker ------------------------------------------------------


def tracker_with(handler: Handler) -> tuple[ActivityTracker, InMemoryStateStore, httpx.AsyncClient]:
    clock = Clock()
    store = InMemoryStateStore(clock=clock)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ActivityTracker(store, SessionProbe(FakeCookies(), client=client), clock=clock), store, client


async def test_confirm_idle_returns_in_flight_without_asking_dsh() -> None:
    dsh = Dsh(idle)
    tracker, store, client = tracker_with(dsh)
    try:
        await store.touch("alice")
        assert store.try_acquire("alice")
        assert await tracker.confirm_idle("alice", ENDPOINT) is IdleVerdict.IN_FLIGHT
        assert dsh.requests == []
    finally:
        await client.aclose()


async def test_confirm_idle_reports_changed_when_a_request_lands_during_the_probe() -> None:
    clock = Clock()
    store = InMemoryStateStore(clock=clock)

    async def request_lands(_request: httpx.Request) -> httpx.Response:
        # DSH says idle, but a request arrived while the probe was in flight.
        clock.advance(seconds=1)
        await store.touch("alice")
        return httpx.Response(200, json=envelope())

    client = httpx.AsyncClient(transport=httpx.MockTransport(request_lands))
    tracker = ActivityTracker(store, SessionProbe(FakeCookies(), client=client), clock=clock)
    try:
        await store.touch("alice")
        verdict = await tracker.confirm_idle("alice", ENDPOINT)
        assert verdict is IdleVerdict.CHANGED
        assert verdict.idle is False
    finally:
        await client.aclose()


async def test_the_tracker_counts_every_probe_and_the_skips_they_caused() -> None:
    dsh = Dsh(busy)
    tracker, store, client = tracker_with(dsh)
    try:
        await store.touch("alice")
        assert tracker.snapshot() == {
            "probes": 0,
            "probe_skips": 0,
            "skips_busy": 0,
            "skips_unknown": 0,
        }
        assert await tracker.confirm_idle("alice", ENDPOINT) is IdleVerdict.BUSY
        assert tracker.snapshot() == {
            "probes": 1,
            "probe_skips": 1,
            "skips_busy": 1,
            "skips_unknown": 0,
        }
        dsh.answer = refused
        assert await tracker.confirm_idle("alice", ENDPOINT) is IdleVerdict.UNKNOWN
        assert tracker.snapshot() == {
            "probes": 2,
            "probe_skips": 2,
            "skips_busy": 1,
            "skips_unknown": 1,
        }
        dsh.answer = idle
        assert (await tracker.confirm_idle("alice", ENDPOINT)).idle is True
        assert tracker.snapshot() == {
            "probes": 3,
            "probe_skips": 2,
            "skips_busy": 1,
            "skips_unknown": 1,
        }
        note = tracker.last_probe("alice")
        assert note is not None and note.verdict is True and note.at == tracker.now()
        assert tracker.last_probe("nobody") is None
    finally:
        await client.aclose()


async def test_idle_for_is_none_until_the_clock_starts() -> None:
    clock = Clock()
    store = InMemoryStateStore(clock=clock)
    tracker = ActivityTracker(store, SessionProbe(FakeCookies()), clock=clock)
    assert await tracker.last_active("alice") is None
    assert await tracker.idle_for("alice") is None
    await tracker.adopt("alice")
    assert await tracker.idle_for("alice") == timedelta(0)
    clock.advance(minutes=5)
    assert await tracker.idle_for("alice") == timedelta(minutes=5)
    assert tracker.in_flight("alice") == 0
    await tracker.removed("alice")
    assert await tracker.last_active("alice") is None


# --- rule 1: idle sleep --------------------------------------------------------


async def test_a_container_below_the_idle_threshold_is_left_alone_and_never_probed(
    make: Make,
) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=29)
    assert await h.reaper.sweep() == SweepReport()
    assert h.dsh.requests == []
    assert h.calls("stop") == []


async def test_an_idle_container_with_no_running_task_is_put_to_sleep(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    report = await h.reaper.sweep()
    assert report == SweepReport(stopped=["alice"])
    assert h.calls("stop") == ["alice"]
    assert len(h.dsh.requests) == 1
    assert h.runtime.state("alice") == "exited"
    # The container's cookies are stale now; its activity record stays.
    assert h.cookies.invalidated == ["alice"]
    assert await h.store.last_active("alice") == START
    assert await h.rows() == [(None, "container.stop", "alice", "reason=idle idle_minutes=31")]
    assert h.tracker.snapshot() == {
        "probes": 1,
        "probe_skips": 0,
        "skips_busy": 0,
        "skips_unknown": 0,
    }
    status = h.reaper.status()
    assert status["stopped_total"] == 1
    assert status["last_sweep"] == {
        "adopted": 0,
        "stopped": 1,
        "removed": 0,
        "skipped": 0,
        "errors": 0,
    }
    assert status["last_sweep_at"] == h.clock.now().isoformat()


async def test_an_idle_stop_closes_the_run_interval_at_the_stop(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    await h.duration.record_start("alice", container_name="dsh-user-alice", role="default")
    h.clock.advance(minutes=31)
    assert (await h.reaper.sweep()).stopped == ["alice"]
    stats = await h.duration.summary_for_user("alice")
    # Asleep: no current run, and only the 31 minutes before the stop count.
    assert (stats.current_run_seconds, stats.total_run_seconds) == (None, 31 * 60)
    assert [(row.stop_reason, as_utc(row.stopped_at)) for row in await runs(h.database)] == [
        ("idle", START + timedelta(minutes=31))
    ]


async def test_a_running_task_keeps_the_container_alive(make: Make) -> None:
    h = make(handler=busy)
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    assert await h.reaper.sweep() == SweepReport(skipped=1)
    assert h.calls("stop") == []
    assert h.runtime.state("alice") == "running"
    assert h.cookies.invalidated == []
    # Counted for the ops view, but never written as an audit row.
    assert h.tracker.snapshot() == {
        "probes": 1,
        "probe_skips": 1,
        "skips_busy": 1,
        "skips_unknown": 0,
    }
    assert await h.rows() == []
    # Every pass asks again, for as long as the task runs.
    await h.reaper.sweep()
    assert len(h.dsh.requests) == 2
    assert h.tracker.snapshot()["skips_busy"] == 2


async def test_an_inconclusive_probe_keeps_the_container_alive(
    make: Make, caplog: pytest.LogCaptureFixture
) -> None:
    h = make(handler=hanging, probe_timeout=0.05)
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    caplog.set_level(logging.INFO, logger=REAPER_LOGGER)
    assert await h.reaper.sweep() == SweepReport(skipped=1)
    assert h.calls("stop") == []
    assert h.tracker.snapshot() == {
        "probes": 1,
        "probe_skips": 1,
        "skips_busy": 0,
        "skips_unknown": 1,
    }
    # Inconclusive means the gateway can no longer read DSH: an operator should hear it.
    assert "reaper kept container user=alice: session/list probe inconclusive" in caplog.text


async def test_an_open_request_keeps_the_container_alive_without_asking_dsh(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    assert h.store.try_acquire("alice")
    assert await h.reaper.sweep() == SweepReport()
    assert h.dsh.requests == []
    assert h.calls("endpoint") == []
    assert h.calls("stop") == []


async def test_an_open_idle_stream_allows_probe_and_stop(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    assert h.store.try_acquire("alice")
    h.store.convert_to_stream("alice")
    assert h.store.active_requests("alice") == 0
    assert h.store.open_streams("alice") == 1
    assert await h.reaper.sweep() == SweepReport(stopped=["alice"])
    assert len(h.dsh.requests) == 1
    assert h.calls("stop") == ["alice"]


async def test_an_open_stream_still_respects_busy_session_list(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    assert h.store.try_acquire("alice")
    h.store.convert_to_stream("alice")
    h.dsh.answer = lambda _request: httpx.Response(200, json=envelope(running=True))
    assert await h.reaper.sweep() == SweepReport(skipped=1)
    assert h.calls("stop") == []


async def test_an_open_stream_still_respects_mid_probe_activity(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    assert h.store.try_acquire("alice")
    h.store.convert_to_stream("alice")

    async def activity_lands(_request: httpx.Request) -> httpx.Response:
        h.clock.advance(seconds=1)
        await h.store.touch("alice")
        return httpx.Response(200, json=envelope())

    h.dsh.answer = activity_lands
    assert await h.reaper.sweep() == SweepReport(skipped=1)
    assert h.calls("stop") == []


async def test_a_request_racing_the_probe_keeps_the_container_alive(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)

    async def request_lands(_request: httpx.Request) -> httpx.Response:
        # DSH says idle, but a request arrived while the probe was in flight.
        h.clock.advance(seconds=1)
        await h.store.touch("alice")
        return httpx.Response(200, json=envelope())

    h.dsh.answer = request_lands
    assert await h.reaper.sweep() == SweepReport(skipped=1)
    assert h.calls("stop") == []
    assert await h.store.last_active("alice") == h.clock.now()


async def test_activity_arriving_during_endpoint_lookup_cancels_sleep(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)

    original_get_endpoint = h.runtime.get_endpoint

    async def lookup_with_request(user_id: str) -> Endpoint | None:
        h.clock.advance(seconds=1)
        await h.store.touch(user_id)
        return await original_get_endpoint(user_id)

    h.runtime.get_endpoint = lookup_with_request  # type: ignore[method-assign]
    assert await h.reaper.sweep() == SweepReport()
    assert h.dsh.requests == []
    assert h.calls("stop") == []
    assert h.runtime.state("alice") == "running"


async def test_a_container_this_process_never_saw_is_adopted_not_stopped(make: Make) -> None:
    h = make()
    h.runtime.add("alice")  # running since before this process, or started outside it
    assert await h.store.last_active("alice") is None
    assert await h.reaper.sweep() == SweepReport(adopted=["alice"])
    assert h.dsh.requests == []
    assert h.calls("stop") == []
    assert await h.store.last_active("alice") == START
    # On the clock now, it sleeps one idle period later like any other.
    h.clock.advance(minutes=31)
    assert await h.reaper.sweep() == SweepReport(stopped=["alice"])


async def test_one_failing_container_does_not_end_the_pass(
    make: Make, caplog: pytest.LogCaptureFixture
) -> None:
    h = make()
    for user in ("alice", "bob", "carol"):
        h.runtime.add(user)
        await h.store.touch(user)
    h.clock.advance(minutes=31)
    h.runtime.stop_errors["alice"] = DockerUnavailableError("engine went away")
    h.runtime.stop_errors["bob"] = RuntimeError("token=must-not-be-logged")
    caplog.set_level(logging.WARNING, logger=REAPER_LOGGER)
    assert await h.reaper.sweep() == SweepReport(stopped=["carol"], errors=2)
    # BackendError messages never carry secrets, so they are shown; anything
    # else is named by type only.
    assert "engine went away" in caplog.text
    assert "must-not-be-logged" not in caplog.text
    assert "RuntimeError" in caplog.text
    # Nothing is claimed that did not happen.
    assert await h.rows() == [(None, "container.stop", "carol", "reason=idle idle_minutes=31")]


async def test_an_unreachable_engine_is_reported_not_raised(
    make: Make, caplog: pytest.LogCaptureFixture
) -> None:
    h = make()
    h.runtime.list_error = DockerUnavailableError("docker down")
    caplog.set_level(logging.WARNING, logger=REAPER_LOGGER)
    assert await h.reaper.sweep() == SweepReport(errors=1)
    assert "docker down" in caplog.text
    assert h.reaper.status()["last_sweep"] == {
        "adopted": 0,
        "stopped": 0,
        "removed": 0,
        "skipped": 0,
        "errors": 1,
    }
    assert await h.reaper.reconcile() == 0


# --- rule 2: shell removal -----------------------------------------------------


async def test_a_stopped_shell_is_removed_after_a_day_and_its_record_dropped(
    make: Make,
) -> None:
    h = make()
    h.runtime.add("bob", state="exited", age=timedelta(hours=25))
    await h.store.touch("bob")
    assert await h.reaper.sweep() == SweepReport(removed=["bob"])
    assert h.calls("remove") == ["bob"]
    # The shell is dropped without a probe, and without ever being started or stopped.
    assert h.calls("stop") == []
    assert h.calls("endpoint") == []
    assert h.dsh.requests == []
    assert h.runtime.state("bob") is None
    assert await h.store.last_active("bob") is None
    assert h.cookies.invalidated == ["bob"]
    assert await h.rows() == [
        (None, "container.remove", "bob", "reason=stopped_too_long stopped_hours=25")
    ]


async def test_a_recently_stopped_shell_is_kept(make: Make) -> None:
    h = make()
    h.runtime.add("bob", state="exited", age=timedelta(hours=23, minutes=59))
    assert await h.reaper.sweep() == SweepReport()
    assert h.calls("remove") == []


@pytest.mark.parametrize("state", ["exited", "created", "dead"])
async def test_a_shell_is_aged_from_when_it_last_ran_or_was_created(
    make: Make, state: str
) -> None:
    h = make()
    container = h.runtime.add("bob", state=state, age=timedelta(hours=25))
    # As Docker reports a shell that was never started: no FinishedAt at all.
    h.runtime.containers["bob"] = replace(container, finished_at=None)
    assert await h.reaper.sweep() == SweepReport(removed=["bob"])


async def test_a_shell_that_cannot_be_aged_is_kept(make: Make) -> None:
    h = make()
    container = h.runtime.add("bob", state="exited")
    h.runtime.containers["bob"] = replace(container, created_at=None, finished_at=None)
    assert await h.reaper.sweep() == SweepReport()
    assert h.calls("remove") == []


@pytest.mark.parametrize("state", ["paused", "restarting", "removing"])
async def test_containers_in_transient_states_are_left_alone(make: Make, state: str) -> None:
    h = make()
    h.runtime.add("bob", state=state, age=timedelta(days=3))
    assert await h.reaper.sweep() == SweepReport()
    assert h.runtime.calls == [("list", "*")]


async def test_the_reaper_only_ever_stops_removes_and_lists(make: Make) -> None:
    h = make()
    h.runtime.add("alice")  # idle: put to sleep
    h.runtime.add("bob", state="exited", age=timedelta(hours=30))  # stale: removed
    h.runtime.add("carol")  # active: untouched
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    await h.store.touch("carol")
    report = await h.reaper.sweep()
    assert report.stopped == ["alice"]
    assert report.removed == ["bob"]
    assert {name for name, _ in h.runtime.calls} == {"list", "endpoint", "stop", "remove"}


# --- rule 3: startup reconcile, audit retention, the loop ----------------------


async def test_reconcile_leaves_no_zombie_after_a_gateway_restart(make: Make) -> None:
    h = make()
    # Left behind by the previous process, with nothing in this one's clock.
    h.runtime.add("alice")
    h.runtime.add("bob")
    h.runtime.add("carol", state="exited", age=timedelta(hours=30))
    assert await h.reaper.reconcile() == 2
    assert await h.store.last_active("alice") == START
    assert await h.store.last_active("bob") == START
    assert await h.store.last_active("carol") is None  # a shell is aged, not tracked
    assert await h.rows() == [(None, "reaper.reconcile", None, "adopted=2")]
    # The stale shell goes on the first pass; the running ones wait a full idle window.
    assert await h.reaper.sweep() == SweepReport(removed=["carol"])
    h.clock.advance(minutes=31)
    assert sorted((await h.reaper.sweep()).stopped) == ["alice", "bob"]
    # Reconciling again neither adopts nor audits twice.
    assert await h.reaper.reconcile() == 0
    # One reconcile row, two stops and one removal.
    assert len(await h.rows()) == 4


async def test_reconcile_survives_an_unreachable_engine(make: Make) -> None:
    h = make()
    h.runtime.list_error = DockerUnavailableError("docker down")
    assert await h.reaper.reconcile() == 0
    assert await h.rows() == []


async def test_prune_audit_deletes_only_rows_past_retention(make: Make) -> None:
    h = make()
    async with h.database.session_factory() as session:
        session.add_all(
            [
                AuditLog(action="test.expired", created_at=START - timedelta(days=31)),
                AuditLog(action="test.edge", created_at=START - timedelta(days=30)),
                AuditLog(action="test.kept", created_at=START - timedelta(days=29)),
                AuditLog(action="test.now", created_at=START),
            ]
        )
        await session.commit()
    assert await h.reaper.prune_audit() == 1
    entries = await h.audit.recent()
    assert [entry.action for entry in entries] == ["test.now", "test.kept", "test.edge"]
    assert await h.reaper.prune_audit() == 0


async def test_the_reaper_works_without_an_audit_store(make: Make) -> None:
    h = make(audit=False)
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    assert await h.reaper.sweep() == SweepReport(stopped=["alice"])
    assert await h.reaper.prune_audit() == 0
    assert await h.rows() == []


async def test_the_loop_reconciles_then_sweeps_until_closed(make: Make) -> None:
    h = make(interval_seconds=0.01)
    h.runtime.add("alice")
    h.reaper.start()
    try:
        await until(lambda: len(h.calls("list")) >= 3)
        assert h.reaper.running is True
        assert await h.store.last_active("alice") == START
        assert (None, "reaper.reconcile", None, "adopted=1") in await h.rows()
    finally:
        await h.reaper.aclose()
    assert h.reaper.running is False
    listed = len(h.calls("list"))
    await asyncio.sleep(0.05)
    assert len(h.calls("list")) == listed
    await h.reaper.aclose()  # closing twice is harmless


async def test_a_failing_pass_does_not_end_the_loop(make: Make) -> None:
    h = make(interval_seconds=0.01)
    h.runtime.list_error = DockerUnavailableError("blip")
    h.reaper.start()
    try:
        await until(lambda: len(h.calls("list")) >= 2)
        assert h.reaper.running is True
        h.runtime.list_error = None
        h.runtime.add("alice")

        def swept_cleanly() -> bool:
            last = h.reaper.status()["last_sweep"]
            return last is not None and last["errors"] == 0

        await until(swept_cleanly)
        assert await h.store.last_active("alice") == START
    finally:
        await h.reaper.aclose()


async def test_closing_while_a_probe_hangs_ends_at_once(make: Make) -> None:
    h = make(handler=hanging, probe_timeout=30)
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    h.reaper.start()
    await until(lambda: len(h.dsh.requests) == 1)
    await asyncio.wait_for(h.reaper.aclose(), 1)
    assert h.reaper.running is False
    assert h.calls("stop") == []


async def test_a_crashed_loop_is_reported_rather_than_silently_gone(
    make: Make, caplog: pytest.LogCaptureFixture
) -> None:
    h = make(interval_seconds=0.01)
    h.runtime.add("alice")

    def fault() -> datetime:
        # A bug in the loop's own control flow, outside the guarded steps.
        raise RuntimeError("control flow bug")

    h.tracker.now = fault  # type: ignore[method-assign]
    caplog.set_level(logging.ERROR, logger=REAPER_LOGGER)
    h.reaper.start()
    await until(lambda: not h.reaper.running)
    status = h.reaper.status()
    assert status["running"] is False
    assert status["error"] == "RuntimeError"
    assert "reaper loop crashed (RuntimeError)" in caplog.text
    # The exception text is not repeated into the log.
    assert "control flow bug" not in caplog.text
    await h.reaper.aclose()


def test_the_reaper_and_tracker_stay_free_of_docker_and_the_proxy() -> None:
    runtime_dir = GATEWAY_DIR / "app" / "runtime"
    for name in ("activity.py", "reaper.py"):
        text = (runtime_dir / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:import docker\b|from docker\b)", text, re.M), name
        # Cookies reach the probe through the structural ``CookieIssuer``; the
        # proxy itself stays an implementation detail.
        assert not re.search(r"^\s*(?:from|import) app\.(?:proxy|routes)\b", text, re.M), name


# --- the run ledger follows the engine -----------------------------------------


async def test_a_sweep_closes_the_interval_of_a_container_that_stopped_on_its_own(
    make: Make,
) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    await h.duration.record_start("alice", container_name="dsh-user-alice", role="default")
    # An hour in, the container dies without the gateway stopping it.
    h.clock.advance(minutes=60)
    died_at = h.clock.now()
    h.runtime.add("alice", state="exited")
    h.clock.advance(hours=6)
    assert await h.reaper.sweep() == SweepReport()

    stats = await h.duration.summary_for_user("alice")
    assert (stats.current_run_seconds, stats.total_run_seconds) == (None, 3600)
    # Back hours later: a fresh interval. The gap was never runtime.
    h.runtime.add("alice")
    await h.duration.record_start("alice", container_name="dsh-user-alice", role="default")
    h.clock.advance(minutes=5)
    stats = await h.duration.summary_for_user("alice")
    assert (stats.current_run_seconds, stats.total_run_seconds) == (300, 3900)
    assert [(row.stop_reason, as_utc(row.stopped_at)) for row in await runs(h.database)] == [
        ("reconcile", died_at),
        (None, None),
    ]


async def test_a_failed_listing_leaves_the_run_intervals_untouched(make: Make) -> None:
    h = make()
    h.runtime.add("alice")
    await h.store.touch("alice")
    await h.duration.record_start("alice", container_name="dsh-user-alice", role="default")
    h.runtime.list_error = DockerUnavailableError("engine down")
    report = await h.reaper.sweep()
    # An engine that cannot be listed says nothing about what is running.
    assert report.errors == 1
    assert (await h.duration.summary_for_user("alice")).current_run_seconds == 0


async def test_a_paused_container_keeps_its_one_interval(make: Make) -> None:
    # A long idle window: the idle rule is not what this test is about.
    h = make(idle_stop_minutes=60)
    h.runtime.add("alice")
    await h.store.touch("alice")
    await h.duration.record_start("alice", container_name="dsh-user-alice", role="default")
    h.clock.advance(minutes=10)
    h.runtime.containers["alice"] = replace(h.runtime.containers["alice"], state="paused")
    h.clock.advance(minutes=10)
    await h.reaper.sweep()
    # Unpaused: the same interval goes on, not a second one over the same minutes.
    h.runtime.containers["alice"] = replace(h.runtime.containers["alice"], state="running")
    h.clock.advance(minutes=10)
    await h.reaper.sweep()
    stats = await h.duration.summary_for_user("alice")
    assert (stats.current_run_seconds, stats.total_run_seconds, stats.run_count) == (
        1800,
        1800,
        1,
    )


async def test_reconcile_opens_an_interval_for_a_running_container_the_ledger_missed(
    make: Make,
) -> None:
    h = make()
    # Left running by the previous gateway process, half an hour ago.
    h.runtime.add("alice", age=timedelta(minutes=30))
    await h.reaper.reconcile()
    assert (await h.duration.summary_for_user("alice")).total_run_seconds == 1800


# --- the audit trail -----------------------------------------------------------


async def test_a_failed_audit_row_is_logged_instead_of_raised(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(AuditStore):
        async def record(self, **kwargs: Any) -> None:
            raise RuntimeError("disk full")

    caplog.set_level(logging.WARNING, logger="app.audit")
    await database.create_all()
    assert await record_audit(None, action="test.skipped") is False
    assert await record_audit(Broken(database), action="test.row") is False
    assert "audit write failed action=test.row: RuntimeError" in caplog.text
    assert await record_audit(AuditStore(database), action="test.row", target="t") is True


async def test_audit_rows_are_cut_to_their_columns_and_read_back_in_utc(
    database: Database,
) -> None:
    await database.create_all()
    audit = AuditStore(database)
    await audit.record(action="a" * 80, actor="u" * 59, target="t" * 300, detail="fields=role")
    (entry,) = await audit.recent()
    assert len(entry.action) == 64
    assert len(entry.target) == 255
    assert entry.actor_user_id == "u" * 59
    assert entry.detail == "fields=role"
    assert entry.created_at.tzinfo == timezone.utc
    assert abs(datetime.now(timezone.utc) - entry.created_at) < timedelta(minutes=1)
    # Out-of-range paging is clamped, not rejected.
    assert await audit.recent(limit=0, offset=-5) == [entry]


# --- admin: the read-only operations view --------------------------------------


async def test_the_console_and_its_apis_are_for_admins_only(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        assert (await client.get("/api/admin/overview")).status_code == 401
        page = await client.get("/admin", follow_redirects=False)
        assert page.status_code == 303
        assert page.headers["location"] == "/login"
        # A cross-site write never reaches a handler.
        cross_site = await client.post(
            "/api/admin/users", json={}, headers={"origin": "https://evil.example"}
        )
        assert cross_site.status_code == 403

        await login(client, "admin", ADMIN_PASSWORD)
        assert (await create(client, "bob", password=BOB_PASSWORD)).status_code == 201
        page = await client.get("/admin", headers={"accept": "text/html"})
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-store"
        assert "管理后台" in page.text
        assert "<strong>管理员</strong>" in page.text
        assert "<!--username-->" not in page.text
        # Nothing from the API is ever parsed as HTML, by the page or by its script.
        script = (GATEWAY_DIR / "app" / "static" / "admin.js").read_text(encoding="utf-8")
        for forbidden in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            assert forbidden not in page.text
            assert forbidden not in script
        # The operations view used to live at /admin/containers; a bookmark still lands on the console.
        moved = await client.get("/admin/containers", follow_redirects=False)
        assert moved.status_code == 303
        assert moved.headers["location"] == "/admin"
        assert moved.headers["cache-control"] == "no-store"

        await client.post("/logout", headers=ORIGIN)
        await login(client, "bob", BOB_PASSWORD)
        for path in ADMIN_PATHS:
            assert (await client.get(path)).status_code == 403, path
        denied = await client.get("/admin", headers={"accept": "text/html"})
        assert denied.status_code == 403
        assert "仅管理员" in denied.text
        assert (await create(client, "carol", password="x")).status_code == 403
        assert (await patch(client, "bob", {"role": "viewer"})).status_code == 403


async def test_overview_reports_containers_activity_and_reaper_counters(apps: Apps) -> None:
    h = apps(handler=busy)
    h.runtime.add("alice")
    h.runtime.add("bob", state="exited", age=timedelta(hours=2))
    h.runtime.add("carol", state="paused")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        assert (await h.app.state.reaper.sweep()).skipped == 1

        response = await client.get("/api/admin/overview")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert body["totals"] == {"running": 1, "stopped": 1, "other": 1}
        assert body["capacity"] == 5

        alice, bob, carol = body["containers"]
        assert alice["user_id"] == "alice"
        assert alice["state"] == "running"
        assert alice["role"] == "default"
        assert alice["last_active"] == START.isoformat()
        assert alice["idle_seconds"] == 31 * 60
        assert alice["in_flight"] == 0
        assert alice["active_requests"] == 0
        assert alice["open_streams"] == 0
        assert alice["container_id"] == "alicealiceal"
        assert alice["last_probe"]["verdict"] == "busy"
        assert alice["last_probe"]["at"] == h.clock.now().isoformat()
        assert bob["state"] == "exited"
        assert bob["last_active"] is None
        assert bob["idle_seconds"] is None
        assert bob["last_probe"] is None
        assert bob["finished_at"] == (START - timedelta(hours=2)).isoformat()
        assert carol["state"] == "paused"

        reaper = body["reaper"]
        assert reaper["running"] is False
        assert reaper["error"] is None
        assert reaper["activity"] == {
            "probes": 1,
            "probe_skips": 1,
            "skips_busy": 1,
            "skips_unknown": 0,
        }
        assert reaper["last_sweep"] == {
            "adopted": 0,
            "stopped": 0,
            "removed": 0,
            "skipped": 1,
            "errors": 0,
        }
        assert (
            reaper["idle_stop_minutes"],
            reaper["stopped_remove_hours"],
            reaper["interval_seconds"],
            reaper["audit_retention_days"],
        ) == (30, 24, 60, 30)
        # Metadata only: the view has no field a secret could ride in.
        for word in ("cookie", "token", "password", "dsh-auth"):
            assert word not in response.text


async def test_overview_answers_503_when_the_engine_cannot_be_listed(apps: Apps) -> None:
    h = apps()
    h.runtime.list_error = DockerUnavailableError("docker down")
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        response = await client.get("/api/admin/overview")
        assert response.status_code == 503
        assert response.json() == {"detail": "runtime unavailable"}
        # The audit stream does not depend on the engine.
        assert (await client.get("/api/admin/audit")).status_code == 200


async def test_audit_stream_is_newest_first_and_bounded(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        for n in range(3):
            await h.app.state.audit.record(action=f"test.row{n}", target="t")

        first = await client.get("/api/admin/audit?limit=2")
        assert first.status_code == 200
        assert [item["action"] for item in first.json()["items"]] == ["test.row2", "test.row1"]
        assert (first.json()["limit"], first.json()["offset"]) == (2, 0)
        rest = await client.get("/api/admin/audit?limit=2&offset=2")
        # The admin's own login is in the trail too, right behind the three rows.
        assert [item["action"] for item in rest.json()["items"]] == ["test.row0", "auth.login"]
        for query in ("limit=0", "limit=501", "offset=-1", "limit=abc"):
            assert (await client.get(f"/api/admin/audit?{query}")).status_code == 422, query


# --- admin: accounts and roles -------------------------------------------------


async def test_an_admin_creates_a_user_and_the_change_is_audited(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        response = await create(client, "bob", password=BOB_PASSWORD)
        assert response.status_code == 201
        user = response.json()["user"]
        assert user["user_id"] == "bob"
        assert user["id_number_masked"] == "**************" + id_number_for("bob")[-4:]
        assert user["role"] == "default"
        assert user["is_admin"] is False
        assert user["is_disabled"] is False
        assert user["last_login_at"] is None
        assert BOB_PASSWORD not in response.text

        (row,) = [
            entry
            for entry in await h.app.state.audit.recent()
            if entry.action == "admin.user_create"
        ]
        assert (row.actor_user_id, row.target, row.detail) == (
            "admin",
            "bob",
            "role=default is_admin=false",
        )

        # The listing shows accounts, never hashes. Newest first: bob was created after admin.
        listed = (await client.get("/api/admin/users")).json()["users"]
        assert [item["user_id"] for item in listed] == ["bob", "admin"]
        assert "password" not in json.dumps(listed)

        # And the account really works.
        await client.post("/logout", headers=ORIGIN)
        await login(client, "bob", BOB_PASSWORD)
        assert (await client.get("/api/me")).json()["role"] == "default"


async def test_create_user_rejects_bad_input_without_echoing_a_password(apps: Apps) -> None:
    h = apps()
    secret = "s3cret-do-not-echo"
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        assert (await create(client, "bob", password=BOB_PASSWORD)).status_code == 201
        assert (await create(client, "bob", password=secret)).status_code == 409
        # A role is assignable only when its preset loads.
        for role in ("nope", "skills", "broken"):
            response = await create(client, "carol", password=secret, role=role)
            assert response.status_code == 422, role

        bodies = [
            [],
            "string",
            {"id_number": "dave"},
            {**account_fields("dave"), "password": 1234, "role": "default"},
            {**account_fields("dave"), "password": secret, "role": "default", "is_admin": "yes"},
            {**account_fields("dave"), "id_number": "", "password": secret, "role": "default"},
            {**account_fields("dave"), "password": "", "role": "default"},
        ]
        for body in bodies:
            response = await client.post("/api/admin/users", json=body, headers=ORIGIN)
            assert response.status_code == 400, body
            assert secret not in response.text
        oversized = await client.post(
            "/api/admin/users", content="x" * 9000, headers={**ORIGIN, "content-type": "application/json"}
        )
        assert oversized.status_code == 400
        # Nothing half-made survives the rejections.
        listed = (await client.get("/api/admin/users")).json()["users"]
        assert [item["user_id"] for item in listed] == ["bob", "admin"]


async def test_an_admin_updates_a_user_and_only_field_names_reach_the_audit(
    apps: Apps,
) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "bob", password=BOB_PASSWORD)
        response = await patch(
            client, "bob", {"role": "viewer", "is_disabled": True, "password": "reset-s3cret-9"}
        )
        assert response.status_code == 200
        assert response.json()["container"] == "none"  # bob has no container
        user = response.json()["user"]
        assert (user["role"], user["is_disabled"], user["is_admin"]) == ("viewer", True, False)

        (row,) = [
            entry
            for entry in await h.app.state.audit.recent()
            if entry.action == "admin.user_update"
        ]
        assert (row.actor_user_id, row.target, row.detail) == (
            "admin",
            "bob",
            "fields=is_disabled,password,role",
        )
        assert "reset-s3cret-9" not in row.detail

        # A disabled account is no longer a principal, password or not.
        await client.post("/logout", headers=ORIGIN)
        assert await try_login(client, "bob", "reset-s3cret-9") == 401
        await login(client, "admin", ADMIN_PASSWORD)
        enabled = await patch(client, "bob", {"is_disabled": False})
        assert enabled.status_code == 200
        assert enabled.json()["user"]["is_disabled"] is False
        await client.post("/logout", headers=ORIGIN)
        # ... and the reset password is the one that works now.
        assert await try_login(client, "bob", BOB_PASSWORD) == 401
        await login(client, "bob", "reset-s3cret-9")
        assert (await client.get("/api/me")).json()["role"] == "viewer"


async def test_update_user_rejects_bad_input(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "bob", password=BOB_PASSWORD)
        cases: list[tuple[dict[str, Any], int]] = [
            ({"nope": 1}, 400),
            ({"role": 5}, 400),
            ({"is_admin": "yes"}, 400),
            ({"password": ""}, 400),
            ({}, 400),
            ({"role": "nope"}, 422),
            ({"role": "broken"}, 422),
        ]
        for changes, status in cases:
            response = await patch(client, "bob", changes)
            assert response.status_code == status, changes
        assert (await patch(client, "nobody", {"role": "viewer"})).status_code == 404
        assert (await patch(client, "NOT_A_LABEL", {"role": "viewer"})).status_code == 404
        raw = await client.patch(
            "/api/admin/users/bob", content="not json", headers={**ORIGIN, "content-type": "application/json"}
        )
        assert raw.status_code == 400
        # bob is untouched by all of it.
        bob = [item for item in (await client.get("/api/admin/users")).json()["users"] if item["user_id"] == "bob"]
        assert (bob[0]["role"], bob[0]["is_admin"], bob[0]["is_disabled"]) == ("default", False, False)


async def test_an_admin_cannot_lock_themselves_out(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        me = (await client.get("/api/me")).json()
        assert me["user_id"] == "admin"
        assert me["is_admin"] is True
        dropped = await patch(client, "admin", {"is_admin": False})
        disabled = await patch(client, "admin", {"is_disabled": True})
        assert dropped.status_code == 400
        assert disabled.status_code == 400
        assert "cannot drop their own admin rights" in dropped.json()["detail"]
        assert (await client.get("/api/me")).json()["is_admin"] is True
        audited = [e.action for e in await h.app.state.audit.recent() if e.action.startswith("admin.")]
        assert audited == []
        # Their own password is another matter.
        assert (await patch(client, "admin", {"password": "new-admin-secret"})).status_code == 200


async def test_a_role_change_sleeps_an_idle_container_but_never_a_busy_one(apps: Apps) -> None:
    h = apps(handler=busy)
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "bob", password=BOB_PASSWORD)
        h.runtime.add("bob")
        await h.store.touch("bob")
        h.clock.advance(minutes=31)

        # A task is running: the container stays, and the admin is told.
        kept = await patch(client, "bob", {"role": "viewer"})
        assert kept.status_code == 200
        assert kept.json()["container"] == "kept"
        assert h.calls("stop") == []
        # An open request counts the same way, without asking DSH.
        assert h.store.try_acquire("bob")
        in_flight = await patch(client, "bob", {"role": "default"})
        assert in_flight.json()["container"] == "kept"
        assert len(h.dsh.requests) == 1
        h.store.release("bob")

        # Nothing running, nothing in flight: the new preset applies right away.
        h.dsh.answer = idle
        stopped = await patch(client, "bob", {"role": "viewer"})
        assert stopped.json()["container"] == "stopped"
        assert h.calls("stop") == ["bob"]
        rows = [
            (entry.actor_user_id, entry.action, entry.target, entry.detail)
            for entry in reversed(await h.app.state.audit.recent())
            if entry.action in {"admin.user_update", "container.stop"}
        ]
        assert rows == [
            ("admin", "admin.user_update", "bob", "fields=role"),
            ("admin", "admin.user_update", "bob", "fields=role"),
            ("admin", "admin.user_update", "bob", "fields=role"),
            ("admin", "container.stop", "bob", "reason=role_changed"),
        ]
        # Changing nothing but a flag never touches the container.
        flags = await patch(client, "bob", {"is_disabled": True})
        assert flags.json()["container"] == "none"


async def test_a_role_change_stop_closes_the_run_interval(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "bob", password=BOB_PASSWORD)
        h.runtime.add("bob")
        await h.store.touch("bob")
        await h.app.state.duration.record_start(
            "bob", container_name="dsh-user-bob", role="default"
        )
        h.clock.advance(minutes=31)
        response = await patch(client, "bob", {"role": "viewer"})
        assert response.json()["container"] == "stopped"
    stats = await h.app.state.duration.summary_for_user("bob")
    assert (stats.current_run_seconds, stats.total_run_seconds) == (None, 31 * 60)
    assert [row.stop_reason for row in await runs(h.app.state.database)] == ["role_changed"]


async def test_updating_password_or_flags_never_sleeps_a_running_container(apps: Apps) -> None:
    h = apps(handler=idle)
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "bob", password=BOB_PASSWORD)
        h.runtime.add("bob")
        await h.store.touch("bob")
        h.clock.advance(minutes=31)

        for changes in (
            {"password": "new-bob-password"},
            {"is_admin": True},
            {"is_disabled": True},
        ):
            response = await patch(client, "bob", changes)
            assert response.status_code == 200
            assert response.json()["container"] == "none"

        assert h.calls("stop") == []
        assert h.dsh.requests == []
        assert h.runtime.state("bob") == "running"
        assert await container_rows(h.app.state.audit) == []


async def test_account_endpoints_need_a_provider_that_manages_accounts(apps: Apps) -> None:
    h = apps(auth=AdminWithoutAccounts())
    async with running(h.app) as client:
        await login(client, "admin", "anything")
        assert (await client.get("/api/admin/users")).status_code == 404
        posted = await client.post(
            "/api/admin/users",
            json={"id_number": "x", "password": "y", "role": "default"},
            headers=ORIGIN,
        )
        assert posted.status_code == 404
        assert (await patch(client, "nobody", {"role": "default"})).status_code == 404
        # The read-only view does not depend on local accounts.
        assert (await client.get("/api/admin/overview")).status_code == 200
        roles = (await client.get("/api/admin/roles")).json()["roles"]
        assert [role["name"] for role in roles] == ["default", "viewer"]
        assert [role["users"] for role in roles] == [0, 0]


async def test_roles_list_shows_who_holds_each_role(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "bob", password=BOB_PASSWORD)
        await create(client, "carol", password="carol-secret-1", role="viewer")
        roles = (await client.get("/api/admin/roles")).json()["roles"]
        # The fresh admin also uses the bundled default preset.
        assert [(role["name"], role["users"]) for role in roles] == [("default", 2), ("viewer", 1)]
        assert roles[0]["display_name"] == "Default"


# --- the launch path stamps the clock and is audited ---------------------------


async def test_a_launch_is_audited_and_stamps_the_clock_before_the_container_starts(
    apps: Apps,
) -> None:
    h = apps()
    seen: list[datetime | None] = []

    async def note_clock() -> None:
        seen.append(await h.store.last_active("alice"))

    h.runtime.on_launch = note_clock
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "alice", password="alice-secret-1")
        await client.post("/logout", headers=ORIGIN)
        await login(client, "alice", "alice-secret-1")
        # Logging in is not workspace activity: the clock has not started.
        assert await h.store.last_active("alice") is None
        response = await client.post("/api/me/container/launch", headers=ORIGIN)
        assert response.status_code == 200
        assert response.json() == {"status": "running", "ready": True, "url": "/u/alice/"}
    # The launch ran after the arrival was stamped, so the reaper already sees
    # this user as active while the container is still coming up.
    assert seen == [START]
    assert await container_rows(h.app.state.audit) == [("alice", "container.launch", "alice", None)]


async def test_a_restart_is_audited_and_stamps_the_clock_before_the_stop(apps: Apps) -> None:
    h = apps()
    seen: list[tuple[datetime | None, str | None]] = []

    async def note_state() -> None:
        seen.append((await h.store.last_active("alice"), h.runtime.state("alice")))

    h.runtime.on_launch = note_state
    h.runtime.add("alice")
    await h.store.touch("alice")
    h.clock.advance(minutes=31)
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "alice", password="alice-secret-1")
        await client.post("/logout", headers=ORIGIN)
        await login(client, "alice", "alice-secret-1")
        # The clock is still stale: a reaper pass right now would find an idle container.
        assert await h.store.last_active("alice") == START
        response = await client.post("/api/me/container/restart", headers=ORIGIN)
        assert response.status_code == 200
        assert response.json()["ready"] is True
    # Stamped before the stop: by the time the old shell is gone the clock is fresh.
    assert seen == [(h.clock.now(), "exited")]
    assert [name for name, _ in h.runtime.calls if name in {"stop", "ensure"}] == ["stop", "ensure"]
    assert await container_rows(h.app.state.audit) == [
        ("alice", "container.restart", "alice", None)
    ]


async def test_a_restart_closes_the_run_interval_and_opens_a_new_one(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        await create(client, "alice", password="alice-secret-1")
        await client.post("/logout", headers=ORIGIN)
        await login(client, "alice", "alice-secret-1")
        assert (await client.post("/api/me/container/launch", headers=ORIGIN)).status_code == 200
        h.clock.advance(minutes=5)
        assert (await client.post("/api/me/container/restart", headers=ORIGIN)).status_code == 200
    stats = await h.app.state.duration.summary_for_user("alice")
    # The restarted shell is a new interval; the five minutes before it are kept.
    assert (stats.current_run_seconds, stats.total_run_seconds) == (0, 300)
    assert [
        (row.stop_reason, as_utc(row.started_at), as_utc(row.stopped_at))
        for row in await runs(h.app.state.database)
    ] == [
        ("user_restart", START, START + timedelta(minutes=5)),
        (None, START + timedelta(minutes=5), None),
    ]


@pytest.mark.parametrize("broken_yaml", ["models: [\n", "name: default\n"])
async def test_a_restart_with_an_invalid_preset_keeps_the_running_container(
    apps: Apps, broken_yaml: str
) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        me = (await client.get("/api/me")).json()
        assert me["role"] == "default" and me["is_admin"] is True
        assert (await client.post("/api/me/container/launch", headers=ORIGIN)).status_code == 200

        preset = h.app.state.settings.presets_dir / "default" / "preset.yaml"
        preset.write_text(broken_yaml, encoding="utf-8")
        response = await client.post("/api/me/container/restart", headers=ORIGIN)
        assert response.status_code == 503
        assert h.runtime.state("admin") == "running"
        assert h.calls("stop") == []


# --- assembly ------------------------------------------------------------------


async def test_create_app_assembles_layer_7_and_starts_the_loop_only_when_enabled(
    tmp_path: Path, database: Database
) -> None:
    clock = Clock()
    store = InMemoryStateStore(clock=clock)
    runtime = FakeRuntime(clock)
    runtime.add("alice")  # left running by the previous gateway process

    off = create_app(
        settings(tmp_path, reaper_enabled=False),
        database=database,
        auth=AdminWithoutAccounts(),
        runtime=runtime,
        state_store=store,
    )
    # Everything is on app.state before any lifespan runs, like the other slots.
    assert isinstance(off.state.reaper, Reaper)
    assert isinstance(off.state.activity, ActivityTracker)
    assert isinstance(off.state.session_probe, SessionProbe)
    assert isinstance(off.state.audit, AuditStore)
    assert off.state.session_probe.timeout == PROBE_TIMEOUT_SECONDS
    assert off.state.session_probe.proto == "http"
    async with off.router.lifespan_context(off):
        await asyncio.sleep(0.02)
        assert off.state.reaper.running is False
        assert runtime.calls == []
    assert off.state.session_probe.closed is True  # the lifespan closed what it built

    runtime.calls.clear()
    dsh = Dsh(idle)
    client = httpx.AsyncClient(transport=httpx.MockTransport(dsh))
    probe = SessionProbe(FakeCookies(), client=client)
    on = create_app(
        settings(tmp_path, reaper_enabled=True),
        database=database,
        auth=AdminWithoutAccounts(),
        runtime=runtime,
        state_store=store,
        session_probe=probe,
        activity=ActivityTracker(store, probe, clock=clock),
    )
    try:
        async with on.router.lifespan_context(on):
            # One listing from the startup reconcile, one from the first sweep.
            await until(lambda: runtime.calls.count(("list", "*")) >= 2)
            assert on.state.reaper.running is True
            assert on.state.reaper.status()["error"] is None
            assert await store.last_active("alice") == START
            # Adopted a moment ago, so there was nothing to ask DSH yet.
            assert dsh.requests == []
        assert on.state.reaper.running is False
        assert runtime.calls.count(("list", "*")) == 2
        # A client the caller injected stays the caller's to close.
        assert probe.closed is False
    finally:
        await client.aclose()

    injected_probe = SessionProbe(FakeCookies())
    borrowed = create_app(
        settings(tmp_path, reaper_enabled=False),
        database=database,
        auth=AdminWithoutAccounts(),
        runtime=runtime,
        state_store=store,
        session_probe=injected_probe,
    )
    try:
        async with borrowed.router.lifespan_context(borrowed):
            pass
        assert injected_probe.closed is False
    finally:
        await injected_probe.aclose()


def test_the_shared_probe_takes_the_public_scheme(tmp_path: Path) -> None:
    cases: list[tuple[dict[str, Any], str]] = [
        ({}, "http"),
        ({"cookie_secure": True}, "https"),
        ({"cookie_secure": True, "public_origin": "https://portal.local"}, "https"),
        ({"public_origin": "http://portal.local:8080"}, "http"),
    ]
    for overrides, proto in cases:
        app = create_app(settings(tmp_path, **overrides))
        assert app.state.session_probe.proto == proto, overrides


async def test_password_reset_revokes_other_sessions_but_keeps_admins_own(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as admin_client:
        await login(admin_client, "admin", ADMIN_PASSWORD)
        await create(admin_client, "bob", password=BOB_PASSWORD)

        # Bob logs in on his own client, then admin resets Bob's password.
        async with AsyncClient(
            transport=ASGITransport(app=h.app), base_url="http://testserver"
        ) as bob_client:
            await login(bob_client, "bob", BOB_PASSWORD)
            assert (await bob_client.get("/api/me")).status_code == 200
            reset = await patch(admin_client, "bob", {"password": "bob-new-password"})
            assert reset.status_code == 200
            assert (await bob_client.get("/api/me")).status_code == 401

        # A second admin session is revoked on self-password change; current one stays alive.
        async with AsyncClient(
            transport=ASGITransport(app=h.app), base_url="http://testserver"
        ) as other_admin:
            await login(other_admin, "admin", ADMIN_PASSWORD)
            assert (await other_admin.get("/api/me")).status_code == 200
            self_reset = await patch(admin_client, "admin", {"password": "admin-new-password"})
            assert self_reset.status_code == 200
            assert (await admin_client.get("/api/me")).status_code == 200
            assert (await other_admin.get("/api/me")).status_code == 401
