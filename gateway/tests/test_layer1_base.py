"""Layer-1 acceptance: Settings guardrails, SQLite WAL base, health probes."""

from __future__ import annotations

import asyncio
import re
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, text

from app.config import Settings, clear_settings_cache
from app.db.database import Database, create_database
from app.db.models import AuditLog, Role, User
from app.main import create_app
from app.runtime.docker_probe import DockerProbe, ping_docker

GATEWAY_DIR = Path(__file__).resolve().parents[1]

# Every env name Settings reads; tests that exercise env / dotenv loading
# clear them first so a local gateway/.env or shell cannot leak in.
SETTING_ENV = (
    "DATA_DIR",
    "DATABASE_URL",
    "PRESETS_DIR",
    "MAX_BODY_MB",
    "COOKIE_SECURE",
    "ALLOW_INSECURE_COOKIES",
    "SESSION_TTL_DAYS",
    "READYZ_TIMEOUT_SECONDS",
    "MAX_USER_LEN",
    "MAX_RUNNING_CONTAINERS",
    "IDLE_STOP_MINUTES",
    "STOPPED_REMOVE_HOURS",
    "REAPER_INTERVAL_SECONDS",
    "AUDIT_RETENTION_DAYS",
    "DOCKER_CONCURRENCY",
    "DOCKER_HOST",
    "PASSWORD_HASHER",
    "BOOTSTRAP_ADMIN_USERNAME",
    "BOOTSTRAP_ADMIN_PASSWORD",
)


def _tmp_database(tmp_path: Path, name: str = "t.db") -> Database:
    return create_database(f"sqlite+aiosqlite:///{(tmp_path / name).as_posix()}")


class _HungPing:
    """Blocking stand-in for a hung Docker socket: waits until released."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self._error = error

    def __call__(self) -> None:
        self.calls += 1
        self.entered.set()
        self.release.wait(timeout=5)
        if self._error is not None:
            raise self._error


@pytest.fixture(autouse=True)
def _clear_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_settings_cache()
    # Layer-2 settings must not leak from a developer shell into layer-1 apps.
    for name in ("PASSWORD_HASHER", "BOOTSTRAP_ADMIN_USERNAME", "BOOTSTRAP_ADMIN_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    yield
    clear_settings_cache()


# --- config.py ---------------------------------------------------------------


def test_settings_reject_insecure_cookies_by_default(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="insecure cookies"):
        Settings(data_dir=tmp_path, cookie_secure=False, allow_insecure_cookies=False)


def test_settings_reject_max_body_below_300(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="MAX_BODY_MB"):
        Settings(
            data_dir=tmp_path,
            allow_insecure_cookies=True,
            max_body_mb=32,
        )


def test_settings_ok_with_explicit_insecure_or_secure(tmp_path: Path) -> None:
    insecure = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    assert insecure.max_body_mb == 300
    assert insecure.max_body_bytes == 300 * 1024 * 1024
    assert insecure.effective_cookie_name == "openharness_session"
    assert insecure.database_url.startswith("sqlite+aiosqlite:///")

    secure = Settings(data_dir=tmp_path, cookie_secure=True)
    assert secure.effective_cookie_name == "__Host-openharness_session"


def test_settings_fail_closed_when_nothing_configures_cookies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """过关标准: neither COOKIE_SECURE=true nor ALLOW_INSECURE_COOKIES=true
    set anywhere -> refuse to start."""
    for name in SETTING_ENV:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError, match="insecure cookies"):
        Settings(data_dir=tmp_path, _env_file=None)

    monkeypatch.setenv("COOKIE_SECURE", "true")
    assert Settings(data_dir=tmp_path, _env_file=None).effective_cookie_name == (
        "__Host-openharness_session"
    )


def test_env_example_loads_and_real_env_vars_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shipped .env.example must parse into the fields it names."""
    for name in SETTING_ENV:
        monkeypatch.delenv(name, raising=False)
    example = GATEWAY_DIR / ".env.example"

    from_example = Settings(data_dir=tmp_path, _env_file=example)
    assert from_example.allow_insecure_cookies is True
    assert from_example.max_body_mb == 300
    assert from_example.max_running_containers == 5
    assert from_example.session_ttl_days == 7
    assert from_example.idle_stop_minutes == 30
    assert from_example.stopped_remove_hours == 24
    assert from_example.audit_retention_days == 30
    assert from_example.readyz_timeout_seconds == 2

    monkeypatch.setenv("MAX_BODY_MB", "512")
    assert Settings(data_dir=tmp_path, _env_file=example).max_body_mb == 512


# --- layering ----------------------------------------------------------------


def test_routes_never_import_docker() -> None:
    """AGENTS.md red line 2: docker-py may only be imported under app/runtime/."""
    app_dir = GATEWAY_DIR / "app"
    offenders = [
        path.relative_to(app_dir).as_posix()
        for layer in ("routes", "proxy")
        for path in (app_dir / layer).rglob("*.py")
        if re.search(
            r"^\s*(?:import docker\b|from docker\b)",
            path.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
    ]
    assert offenders == []


# --- runtime/docker_probe.py -------------------------------------------------


def test_docker_probe_bounds_and_closes_the_docker_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    class FakeClient:
        def ping(self) -> bool:
            seen["pinged"] = True
            if seen.get("unreachable"):
                raise ConnectionError("socket proxy unreachable")
            return seen.get("healthy", True)

        def close(self) -> None:
            seen["closed"] = True

    def from_env(**kwargs: object) -> FakeClient:
        seen.update(kwargs)
        return FakeClient()

    monkeypatch.setitem(sys.modules, "docker", types.SimpleNamespace(from_env=from_env))

    ping_docker(call_timeout=2.5)
    assert seen == {"timeout": 2.5, "pinged": True, "closed": True}

    seen["healthy"] = False
    with pytest.raises(RuntimeError, match="returned false"):
        ping_docker(call_timeout=2.5)

    seen["unreachable"] = True
    with pytest.raises(ConnectionError):
        ping_docker(call_timeout=2.5)
    assert seen["closed"] is True


@pytest.mark.asyncio
async def test_docker_probe_shares_one_in_flight_ping() -> None:
    ping = _HungPing(error=ConnectionError("docker engine hung"))
    probe = DockerProbe(call_timeout=1.0, ping=ping)
    first = asyncio.create_task(probe())
    await asyncio.to_thread(ping.entered.wait, 5)

    # The first ping is still blocked: a second caller joins it.
    second = asyncio.create_task(probe())
    await asyncio.sleep(0.01)
    assert not second.done()
    assert ping.calls == 1

    ping.release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(isinstance(result, ConnectionError) for result in results)

    # That ping is over: the next caller starts a fresh one.
    with pytest.raises(ConnectionError):
        await probe()
    assert ping.calls == 2


@pytest.mark.asyncio
async def test_docker_probe_survives_a_caller_timing_out() -> None:
    ping = _HungPing()
    probe = DockerProbe(call_timeout=1.0, ping=ping)

    # /readyz gives up on a slow ping at its deadline.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(probe(), timeout=0.05)

    # The ping is still running for whoever comes next.
    patient = asyncio.create_task(probe())
    await asyncio.sleep(0.01)
    assert not patient.done()

    ping.release.set()
    await patient
    assert ping.calls == 1


@pytest.mark.asyncio
async def test_readyz_does_not_pile_up_probe_threads(tmp_path: Path) -> None:
    """A hung Docker socket must not fill the shared thread pool (red line 3)."""
    settings = Settings(
        data_dir=tmp_path,
        allow_insecure_cookies=True,
        readyz_timeout_seconds=0.2,
    )
    database = _tmp_database(tmp_path)
    ping = _HungPing()
    app = create_app(
        settings, database=database, docker_ping=DockerProbe(call_timeout=1.0, ping=ping)
    )
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.gather(*(client.get("/readyz") for _ in range(40)))

            # Every caller hit the deadline; exactly one ping is behind them.
            assert {resp.status_code for resp in responses} == {503}
            assert ping.calls == 1
            ping.release.set()


# --- db/ ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_database_creates_three_tables_and_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "openharness.db"
    database = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    await database.create_all()

    async with database.session_factory() as session:
        role = Role(name="default", display_name="Default", description="demo")
        session.add(role)
        await session.flush()
        session.add(
            User(
                user_id="alice",
                username="alice",
                password_hash="scrypt$test",
                role_id=role.id,
                is_admin=False,
            )
        )
        session.add(
            AuditLog(actor_user_id="alice", action="login", target="self", detail=None)
        )
        await session.commit()

        users = (await session.execute(select(User))).scalars().all()
        assert len(users) == 1
        assert users[0].role_id == role.id
        assert users[0].is_disabled is False

        mode = (await session.execute(text("PRAGMA journal_mode"))).scalar()
        assert str(mode).lower() == "wal"

        # Exactly the three base tables — no business tables mixed in.
        tables = (
            await session.execute(
                text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            )
        ).scalars().all()
        assert sorted(tables) == ["audit_logs", "roles", "users"]

    await database.dispose()


# --- routes/health.py ---------------------------------------------------------


@pytest.mark.asyncio
async def test_healthz_alive_without_touching_dependencies(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    database = _tmp_database(tmp_path)

    async def down() -> None:
        raise RuntimeError("dependency is down")

    database.ping = down
    app = create_app(settings, database=database, docker_ping=down)
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}

            # Both dependencies really are down: readiness has to say so.
            ready = await client.get("/readyz")
            assert ready.status_code == 503
            assert ready.json()["checks"] == {"database": "fail", "docker": "fail"}


@pytest.mark.asyncio
async def test_readyz_ok_and_fail_paths(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    database = _tmp_database(tmp_path)

    async def docker_ok() -> None:
        return None

    app = create_app(settings, database=database, docker_ping=docker_ok)
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            ok = await client.get("/readyz")
            assert ok.status_code == 200
            body = ok.json()
            assert body["status"] == "ready"
            assert body["checks"] == {"database": "ok", "docker": "ok"}

    async def docker_down() -> None:
        raise RuntimeError("socket proxy unreachable")

    app2 = create_app(settings, database=database, docker_ping=docker_down)
    transport2 = ASGITransport(app=app2)
    async with app2.router.lifespan_context(app2):
        async with AsyncClient(transport=transport2, base_url="http://test") as client:
            bad = await client.get("/readyz")
            assert bad.status_code == 503
            payload = bad.json()
            assert payload["status"] == "not_ready"
            assert payload["checks"]["database"] == "ok"
            assert payload["checks"]["docker"] == "fail"


@pytest.mark.asyncio
async def test_readyz_checks_share_one_deadline(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        allow_insecure_cookies=True,
        readyz_timeout_seconds=1.0,
    )
    database = _tmp_database(tmp_path)

    async def hang() -> None:
        await asyncio.sleep(30)

    database.ping = hang
    app = create_app(settings, database=database, docker_ping=hang)
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            started = time.perf_counter()
            resp = await client.get("/readyz")
            elapsed = time.perf_counter() - started

    assert resp.status_code == 503
    assert resp.json() == {
        "status": "not_ready",
        "checks": {"database": "fail", "docker": "fail"},
    }
    # One deadline for every check, not one per check (that would take ~2s).
    assert elapsed < settings.readyz_timeout_seconds * 1.5


@pytest.mark.asyncio
async def test_readyz_keeps_results_finished_before_the_deadline(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        allow_insecure_cookies=True,
        readyz_timeout_seconds=0.5,
    )
    database = _tmp_database(tmp_path)

    async def hang() -> None:
        await asyncio.sleep(30)

    app = create_app(settings, database=database, docker_ping=hang)
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/readyz")

    assert resp.status_code == 503
    assert resp.json() == {
        "status": "not_ready",
        "checks": {"database": "ok", "docker": "fail"},
    }


@pytest.mark.asyncio
async def test_readyz_runs_checks_concurrently(tmp_path: Path) -> None:
    """Each check only returns once the other one has started."""
    settings = Settings(
        data_dir=tmp_path,
        allow_insecure_cookies=True,
        readyz_timeout_seconds=1.0,
    )
    database = _tmp_database(tmp_path)
    both_started = asyncio.Event()
    running = 0

    async def wait_for_the_other_check() -> None:
        nonlocal running
        running += 1
        if running == 2:
            both_started.set()
        await both_started.wait()
        running -= 1

    database.ping = wait_for_the_other_check
    app = create_app(settings, database=database, docker_ping=wait_for_the_other_check)
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/readyz")

    # Run one after the other, neither check could ever finish.
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "checks": {"database": "ok", "docker": "ok"}}
