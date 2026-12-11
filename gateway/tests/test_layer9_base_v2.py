"""Layer-9 acceptance: SQLite migrations, duration persistence, Fail-Closed LRU eviction, and preset_hash."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import docker
import httpx
import pytest
import yaml
from docker.errors import NotFound
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import Connection, create_engine, select, text

from app.audit import AuditStore
from app.auth.local_db import LocalDBAuth
from app.config import Settings
from app.db import migrations
from app.db.database import Database, create_database
from app.db.migrations import LATEST_SCHEMA_VERSION, SchemaVersionError
from app.db.models import AuditLog, CompanionDevice, ContainerRun, Role, User
from app.llm_proxy import LLM_TOKEN_ENV
from app.main import create_app
from app.presets.injector import PresetInjector, compute_preset_hash, render_cordis_patch
from app.presets.manager import PresetManager
from app.presets.schemas import (
    PATCH_MOUNT,
    PERSONAL_VOLUME,
    SKILLS_MOUNT,
    CompanionMcpSpec,
    ContainerLaunchSpec,
    MountSpec,
    RolePreset,
)
from app.runtime.activity import ActivityTracker, SessionProbe
from app.runtime.base import (
    MANAGED_BY,
    MANAGED_BY_LABEL,
    PRESET_HASH_LABEL,
    ROLE_LABEL,
    USER_LABEL,
    CapacityError,
    Endpoint,
    InMemoryStateStore,
    ManagedContainer,
    container_name,
)
from app.runtime.docker_backend import DockerBackend
from app.runtime.duration import RunDurationStore

IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
KEY_ENV = "OPENHARNESS_LLM_SUBKEY"
KEY = "sk-layer9-test"
GATEWAY_SECRET = b"layer9-unit-test-secret-0123456789abcd"
PROXY_URL = "http://gateway:8080/internal/llm/v1"
START = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
_NEVER = "0001-01-01T00:00:00Z"


class _JsLoader(yaml.SafeLoader):
    pass


_JsLoader.add_constructor(
    "tag:yaml.org,2002:js", lambda loader, node: loader.construct_scalar(node)
)


class _Clock:
    def __init__(self, initial: datetime = START) -> None:
        self._now = initial

    def __call__(self) -> datetime:
        return self._now

    def advance(self, **delta: int) -> None:
        self._now += timedelta(**delta)


# --- minimal fake engine for Layer-9 LRU + preset_hash tests -----------------


class _FakeVolume:
    def __init__(self, name: str, labels: dict[str, str] | None) -> None:
        self.name = name
        self.labels = labels or {}


class _FakeImage:
    def __init__(self, image_id: str) -> None:
        self.id = image_id


class _FakeContainer:
    def __init__(
        self,
        engine: _FakeEngine,
        name: str,
        image: str,
        labels: dict[str, str],
        kwargs: dict[str, Any],
    ) -> None:
        self.engine = engine
        self.name = name
        self.kwargs = kwargs
        self.attrs: dict[str, Any] = {
            "Id": f"{engine.next_id():064x}",
            "Name": f"/{name}",
            "Created": int(engine.now().timestamp()),
            "Image": engine.image_id,
            "Config": {"Image": image, "Labels": dict(labels)},
            "State": {
                "Status": "created",
                "Running": False,
                "ExitCode": 0,
                "StartedAt": _NEVER,
                "FinishedAt": _NEVER,
            },
            "NetworkSettings": {"Ports": {}, "Networks": {}},
        }

    def start(self) -> None:
        self.engine.starts.append(self.name)
        self.attrs["State"].update(
            Status="running",
            Running=True,
            ExitCode=0,
            StartedAt=self.engine.now().isoformat(),
            FinishedAt=_NEVER,
        )
        network = self.kwargs.get("network")
        if network is not None:
            self.attrs["NetworkSettings"]["Networks"] = {
                network: {"IPAddress": self.engine.next_ip()}
            }

    def stop(self, timeout: int | None = None) -> None:
        self.engine.stops.append((self.name, timeout))
        if self.attrs["State"]["Status"] == "running":
            self.attrs["State"].update(
                Status="exited",
                Running=False,
                ExitCode=0,
                FinishedAt=self.engine.now().isoformat(),
            )
            networks = self.attrs["NetworkSettings"]["Networks"]
            self.attrs["NetworkSettings"]["Networks"] = {
                name: {"IPAddress": ""} for name in networks
            }

    def remove(self, v: bool = False, link: bool = False, force: bool = False) -> None:
        self.engine.removals.append((self.name, v, force))
        if self.attrs["State"]["Status"] == "running" and not force:
            raise docker.errors.APIError("cannot remove a running container")
        self.engine.store.pop(self.name, None)


def _matches_label(labels: dict[str, str], selector: str) -> bool:
    key, sep, value = selector.partition("=")
    return key in labels if not sep else labels.get(key) == value


class _FakeEngine:
    def __init__(self, clock: _Clock) -> None:
        self.now = clock
        self.image_ref = IMAGE
        self.image_id = "sha256:img-v1"
        self.store: dict[str, _FakeContainer] = {}
        self.volume_store: dict[str, _FakeVolume] = {}
        self.starts: list[str] = []
        self.stops: list[tuple[str, int | None]] = []
        self.removals: list[tuple[str, bool, bool]] = []
        self._seq = 0
        self._port = 41000
        self.containers = self._Containers(self)
        self.volumes = self._Volumes(self)
        self.images = self._Images(self)

    def next_id(self) -> int:
        self._seq += 1
        return self._seq

    def next_ip(self) -> str:
        self._port += 1
        return f"172.21.0.{self._port - 41000}"

    def close(self) -> None:
        return None

    class _Containers:
        def __init__(self, engine: _FakeEngine) -> None:
            self._e = engine

        def create(self, image: str, **kwargs: Any) -> _FakeContainer:
            if image != self._e.image_ref:
                raise docker.errors.ImageNotFound(image)
            name = kwargs["name"]
            c = _FakeContainer(self._e, name, image, kwargs.get("labels") or {}, kwargs)
            self._e.store[name] = c
            return c

        def get(self, name: str) -> _FakeContainer:
            if name not in self._e.store:
                raise NotFound(name)
            return self._e.store[name]

        def list(
            self, all: bool = False, filters: dict[str, Any] | None = None, **_kw: Any
        ) -> list[_FakeContainer]:
            items = list(self._e.store.values())
            if not all:
                items = [c for c in items if c.attrs["State"]["Status"] == "running"]
            selector = (filters or {}).get("label")
            if selector:
                items = [
                    c
                    for c in items
                    if _matches_label(c.attrs["Config"]["Labels"], str(selector))
                ]
            return items

    class _Volumes:
        def __init__(self, engine: _FakeEngine) -> None:
            self._e = engine

        def get(self, name: str) -> _FakeVolume:
            if name not in self._e.volume_store:
                raise NotFound(name)
            return self._e.volume_store[name]

        def create(self, name: str, labels: dict[str, str] | None = None) -> _FakeVolume:
            vol = _FakeVolume(name, labels)
            self._e.volume_store[name] = vol
            return vol

    class _Images:
        def __init__(self, engine: _FakeEngine) -> None:
            self._e = engine

        def get(self, name: str) -> _FakeImage:
            if name != self._e.image_ref:
                raise docker.errors.ImageNotFound(name)
            return _FakeImage(self._e.image_id)


class _FakeCookies:
    async def get_cookie(
        self,
        user_id: str,
        endpoint: Endpoint,
        authority_host: str,
        proto: str,
        *,
        stale_cookie: str | None = None,
    ) -> str:
        return f"dsh-auth-sid={user_id}"

    def invalidate_entry(
        self, user_id: str, dial_authority: str, authority_host: str, proto: str
    ) -> None:
        return None

    def invalidate(self, user_id: str) -> None:
        return None


def _session_list_response(*, running: bool) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "type": "server-response",
            "rpcId": "openharness-probe",
            "result": {
                "ok": True,
                "value": {
                    "items": [
                        {
                            "sessionId": "s1",
                            "running": running,
                            "updatedAt": "2026-12-07T00:00:00.000Z",
                            "cwd": PERSONAL_VOLUME + "/workspace",
                        }
                    ]
                },
            },
        },
    )


def _write_preset(root: Path, name: str = "default") -> Path:
    preset_dir = root / name
    (preset_dir / "skills" / "corp-hello").mkdir(parents=True, exist_ok=True)
    (preset_dir / "skills" / "corp-hello" / "SKILL.md").write_text("# Corp Hello\n", encoding="utf-8")
    doc = {
        "name": name,
        "display_name": name.title(),
        "description": "test role",
        "image": IMAGE,
        "skills_dir": "skills",
        "llm": {
            "route": "lan-gateway",
            "display_name": "LAN Model Gateway",
            "api": "openai-completions",
            "base_url": "http://llm-gateway.internal:8000/v1",
            "api_key_env": KEY_ENV,
            "models": [
                {
                    "id": "deepseek-v3",
                    "name": "DeepSeek V3",
                    "context_window": 65536,
                    "max_tokens": 8192,
                }
            ],
        },
        "default_provider": "lan-gateway",
        "default_model": "deepseek-v3",
        "mcp_servers": [
            {
                "name": "corp-kb",
                "transport": "streamable-http",
                "url": "http://mcp-kb.internal:8080/mcp",
                "headers": {"X-OpenHarness-Role": name},
            }
        ],
        "plugin_registry": "http://verdaccio:4873/",
        "plugin_index_url": "http://verdaccio:4873/index.json",
    }
    (preset_dir / "preset.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return preset_dir


def _make_spec(patch_yaml: str = "- id: agent-default-model\n", preset_hash: str = "") -> ContainerLaunchSpec:
    return ContainerLaunchSpec(
        image=IMAGE,
        env={"DSH_BUNDLED_SKILL_DIR": SKILLS_MOUNT},
        mounts=[
            MountSpec(source="/srv/presets/default/skills", target=SKILLS_MOUNT),
            MountSpec(source="/srv/out/default/cordis.patch.yml", target=PATCH_MOUNT),
        ],
        patch_yaml=patch_yaml,
        patch_path="/srv/out/default/cordis.patch.yml",
        llm_api_key_env=KEY_ENV,
        llm_proxy_token_env=LLM_TOKEN_ENV,
        preset_hash=preset_hash,
    )


# --- 1. SQLite idempotent migrator -------------------------------------------


async def test_fresh_database_migrates_to_the_latest_version_with_all_tables_and_indexes(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fresh.db"
    db = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    try:
        version = await db.migrate()
        assert version == LATEST_SCHEMA_VERSION
        # Idempotent second run.
        assert await db.migrate() == LATEST_SCHEMA_VERSION

        async with db.session_factory() as session:
            user_version = (await session.execute(text("PRAGMA user_version"))).scalar()
            assert user_version == LATEST_SCHEMA_VERSION
            # v1 creates the phase-1 shape; the later steps bring ``users`` up to the model's.
            columns = {
                row[1]
                for row in (await session.execute(text("PRAGMA table_info(users)"))).fetchall()
            }
            assert {"full_name", "department", "phone", "is_disabled"} <= columns
            tables = (
                await session.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
                )
            ).scalars().all()
            assert sorted(tables) == [
                "audit_logs",
                "companion_devices",
                "container_runs",
                "llm_usage_events",
                "roles",
                "token_quotas",
                "users",
            ]
            indexes = (
                await session.execute(
                    text("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")
                )
            ).scalars().all()
            for expected in (
                "ix_container_runs_user_started",
                "ix_llm_usage_created_user",
                "ix_llm_usage_role_created",
                "ix_llm_usage_model_created",
                "uq_companion_devices_active_user",
            ):
                assert expected in indexes

            # Partial unique index allows multiple revoked devices, at most one active.
            session.add(
                CompanionDevice(
                    user_id="alice",
                    token_hash="h1",
                    device_name="old-pc",
                    platform="windows",
                    revoked_at=START,
                )
            )
            session.add(
                CompanionDevice(
                    user_id="alice",
                    token_hash="h2",
                    device_name="new-pc",
                    platform="linux",
                    revoked_at=None,
                )
            )
            await session.commit()
            session.add(
                CompanionDevice(
                    user_id="alice",
                    token_hash="h3",
                    device_name="dup-pc",
                    platform="windows",
                    revoked_at=None,
                )
            )
            with pytest.raises(Exception):
                await session.commit()
            await session.rollback()
    finally:
        await db.dispose()


@pytest.mark.parametrize("with_is_disabled", [False, True])
async def test_legacy_phase1_sqlite_migrates_without_data_loss(
    tmp_path: Path, with_is_disabled: bool
) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE roles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name VARCHAR(64) NOT NULL UNIQUE,
                display_name VARCHAR(128) NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        extra_col = ", is_disabled BOOLEAN NOT NULL DEFAULT 0" if with_is_disabled else ""
        conn.execute(
            f"""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id VARCHAR(59) NOT NULL UNIQUE,
                username VARCHAR(64) NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL,
                role_id INTEGER NOT NULL REFERENCES roles (id),
                is_admin BOOLEAN NOT NULL DEFAULT 0{extra_col},
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_login_at DATETIME NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_user_id VARCHAR(59) NULL,
                action VARCHAR(64) NOT NULL,
                target VARCHAR(255) NULL,
                detail TEXT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute("INSERT INTO roles (name, display_name) VALUES ('default', 'Default')")
        conn.execute(
            "INSERT INTO users (user_id, username, password_hash, role_id, is_admin) "
            "VALUES ('alice', 'alice', 'scrypt$abc', 1, 0)"
        )
        conn.execute(
            "INSERT INTO audit_logs (actor_user_id, action, target) VALUES ('alice', 'auth.login', 'alice')"
        )
        conn.commit()
    finally:
        conn.close()

    db = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    try:
        assert await db.migrate() == LATEST_SCHEMA_VERSION
        assert await db.migrate() == LATEST_SCHEMA_VERSION
        async with db.session_factory() as session:
            user = (await session.execute(select(User).where(User.user_id == "alice"))).scalar_one()
            assert user.username == "alice"
            assert user.is_disabled is False
            # The profile columns arrived with v3; an account that predates them has none.
            assert (user.full_name, user.department, user.phone) == (None, None, None)
            role = (await session.execute(select(Role).where(Role.name == "default"))).scalar_one()
            assert role.display_name == "Default"
            audit = (await session.execute(select(AuditLog))).scalars().all()
            assert len(audit) == 1
            assert audit[0].action == "auth.login"
    finally:
        await db.dispose()


async def test_a_database_from_before_sign_up_gains_the_profile_columns(tmp_path: Path) -> None:
    """Schema version 2 is what every deployment had before self-service sign-up.

    Step 3 adds three columns to ``users`` and touches nothing else; running it on a
    database that already has one of them adds nothing twice.
    """
    db_path = tmp_path / "v2.db"
    url = f"sqlite:///{db_path.as_posix()}"
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            migrations._migrate_v1(conn)
            migrations._migrate_v2(conn)
            conn.execute(text("INSERT INTO roles (name, display_name) VALUES ('default', 'Default')"))
            conn.execute(
                text(
                    "INSERT INTO users (user_id, username, password_hash, role_id, is_admin) "
                    "VALUES ('admin', 'admin', 'argon2$abc', 1, 1)"
                )
            )
            conn.exec_driver_sql("PRAGMA user_version = 2")
    finally:
        engine.dispose()

    db = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    try:
        assert await db.migrate() == LATEST_SCHEMA_VERSION == 3
        async with db.session_factory() as session:
            user = (await session.execute(select(User).where(User.user_id == "admin"))).scalar_one()
            assert (user.username, user.password_hash, user.is_admin) == ("admin", "argon2$abc", True)
            assert (user.full_name, user.department, user.phone) == (None, None, None)
            # The upgraded table accepts a profile.
            user.full_name, user.phone = "管理员", "13800138000"
            await session.commit()
    finally:
        await db.dispose()

    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            migrations._migrate_v3(conn)
            conn.exec_driver_sql("ALTER TABLE users DROP COLUMN department")
            migrations._migrate_v3(conn)
            columns = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(users)").fetchall()]
            kept = conn.execute(text("SELECT full_name, department, phone FROM users")).fetchall()
    finally:
        engine.dispose()
    assert columns.count("full_name") == 1 and columns.count("phone") == 1
    assert "department" in columns
    assert kept == [("管理员", None, "13800138000")]


async def test_migrator_rejects_newer_schema_version(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    finally:
        conn.close()

    db = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    try:
        with pytest.raises(SchemaVersionError, match="99"):
            await db.migrate()
    finally:
        await db.dispose()


async def test_a_failed_migration_step_is_rolled_back_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 'partial.db').as_posix()}")
    steps_run: list[int] = []

    def half_of_v2(conn: Connection) -> None:
        steps_run.append(2)
        migrations._migrate_v2(conn)
        raise RuntimeError("disk full after the tables were written")

    def whole_of_v2(conn: Connection) -> None:
        steps_run.append(2)
        migrations._migrate_v2(conn)

    v1 = (1, migrations._migrate_v1)
    v3 = (3, migrations._migrate_v3)
    monkeypatch.setattr(migrations, "_MIGRATIONS", (v1, (2, half_of_v2)))
    try:
        with pytest.raises(RuntimeError, match="disk full"):
            await db.migrate()
        async with db.session_factory() as session:
            version = (await session.execute(text("PRAGMA user_version"))).scalar()
            tables = (
                await session.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
            ).scalars().all()
        # Step 1 was committed on its own; the failed step 2 left no table and no version.
        assert version == 1
        assert "users" in tables
        assert "container_runs" not in tables

        # The next start picks up at the failed step, not from the top.
        monkeypatch.setattr(migrations, "_MIGRATIONS", (v1, (2, whole_of_v2), v3))
        assert await db.migrate() == LATEST_SCHEMA_VERSION
        assert steps_run == [2, 2]
    finally:
        await db.dispose()


# --- 2. Container duration persistence ---------------------------------------


async def test_duration_store_tracks_cycles_and_reconciles_state(database: Database) -> None:
    await database.migrate()
    clock = _Clock()
    store = RunDurationStore(database, clock=clock)

    assert await store.record_start("alice", container_name="dsh-user-alice", role="default") is True
    # Idempotent repeat start for the same shell and role.
    assert await store.record_start("alice", container_name="dsh-user-alice", role="default") is False

    clock.advance(minutes=10)
    mid = await store.summary_for_user("alice")
    assert mid.current_run_seconds == 600
    assert mid.total_run_seconds == 600
    assert mid.run_count == 1

    assert await store.record_stop("alice", reason="idle") == 1
    clock.advance(minutes=5)
    after_stop = await store.summary_for_user("alice")
    assert after_stop.current_run_seconds is None
    assert after_stop.current_run_started_at is None
    assert after_stop.total_run_seconds == 600

    # Second run accumulates onto historical total.
    assert await store.record_start("alice", container_name="dsh-user-alice", role="default") is True
    clock.advance(minutes=3)
    second = await store.summary_for_user("alice")
    assert second.current_run_seconds == 180
    assert second.total_run_seconds == 780
    assert second.run_count == 2

    # Reconcile: alice disappeared/exited at +2m, bob started externally 2m ago.
    bob_started = clock() - timedelta(minutes=2)
    alice_finished = clock() - timedelta(minutes=1)
    report = await store.reconcile(
        [
            ManagedContainer(
                user_id="alice",
                name="dsh-user-alice",
                container_id="a" * 64,
                state="exited",
                image=IMAGE,
                role="default",
                created_at=START,
                finished_at=alice_finished,
                exit_code=0,
            ),
            ManagedContainer(
                user_id="bob",
                name="dsh-user-bob",
                container_id="b" * 64,
                state="running",
                image=IMAGE,
                role="default",
                created_at=bob_started,
                finished_at=None,
                exit_code=0,
                started_at=bob_started,
            ),
        ]
    )
    assert (report.opened, report.closed) == (1, 1)

    all_stats = await store.summary_all()
    assert all_stats["alice"].current_run_seconds is None
    assert all_stats["alice"].total_run_seconds == 720  # 600 + (180 - 60)
    assert all_stats["bob"].current_run_seconds == 120
    assert all_stats["bob"].total_run_seconds == 120


async def test_duplicate_open_intervals_are_cut_where_the_kept_one_begins(
    database: Database,
) -> None:
    await database.migrate()
    clock = _Clock()
    store = RunDurationStore(database, clock=clock)
    naive = START.replace(tzinfo=None)

    async def seed_a_race(user: str) -> None:
        # Two writers raced on one running shell: a pass opened the first row
        # from the engine's start time, the launch the second a minute later.
        async with database.session_factory() as session:
            session.add_all(
                [
                    ContainerRun(
                        user_id=user,
                        container_name=f"dsh-user-{user}",
                        role="default",
                        started_at=naive - timedelta(minutes=1),
                    ),
                    ContainerRun(
                        user_id=user,
                        container_name=f"dsh-user-{user}",
                        role="default",
                        started_at=naive,
                    ),
                ]
            )
            await session.commit()

    alice = ManagedContainer(
        user_id="alice",
        name="dsh-user-alice",
        container_id="a" * 64,
        state="running",
        image=IMAGE,
        role="default",
        created_at=START,
        finished_at=None,
        exit_code=0,
        started_at=START,
    )
    await seed_a_race("alice")
    clock.advance(minutes=10)
    assert (await store.reconcile([alice])).closed == 1
    alice_stats = await store.summary_for_user("alice")
    # Counted once from the earlier start, not once per row.
    assert (alice_stats.current_run_seconds, alice_stats.total_run_seconds) == (600, 660)

    # A launch that finds two rows open takes the same cut.
    await seed_a_race("bob")
    clock.advance(minutes=10)
    started = await store.record_start("bob", container_name="dsh-user-bob", role="default")
    assert started is False
    bob_stats = await store.summary_for_user("bob")
    assert (bob_stats.current_run_seconds, bob_stats.total_run_seconds) == (1200, 1260)


# --- 3. Fail-Closed LRU eviction ---------------------------------------------


def _build_lru_rig(
    tmp_path: Path,
    database: Database,
    *,
    max_running: int = 2,
    probe_handler: Any = None,
) -> tuple[DockerBackend, _FakeEngine, ActivityTracker, InMemoryStateStore, RunDurationStore, AuditStore, _Clock]:
    clock = _Clock()
    engine = _FakeEngine(clock)
    store = InMemoryStateStore(clock=clock)
    transport = httpx.MockTransport(
        probe_handler or (lambda req: _session_list_response(running=False))
    )
    probe = SessionProbe(
        _FakeCookies(),
        client=httpx.AsyncClient(transport=transport, trust_env=False),
    )
    tracker = ActivityTracker(store, probe, clock=clock)
    audit = AuditStore(database)
    duration = RunDurationStore(database, clock=clock)
    settings = Settings(
        data_dir=tmp_path,
        allow_insecure_cookies=True,
        max_running_containers=max_running,
    )
    backend = DockerBackend(
        settings,
        client_factory=lambda _t: engine,
        readiness=lambda _ep: asyncio.sleep(0, result=True),
        secrets=lambda name: KEY if name == KEY_ENV else None,
        poll_interval=0.005,
        gateway_secret=GATEWAY_SECRET,
        activity=tracker,
        audit=audit,
        duration=duration,
    )
    return backend, engine, tracker, store, duration, audit, clock


async def test_lru_evicts_oldest_idle_container_and_preserves_volume(
    tmp_path: Path, database: Database
) -> None:
    await database.migrate()
    backend, engine, _tracker, store, duration, audit, clock = _build_lru_rig(tmp_path, database)
    spec = _make_spec()

    await backend.ensure_running("alice", role="default", spec=spec)
    await duration.record_start("alice", container_name="dsh-user-alice", role="default")
    await store.touch("alice")

    clock.advance(minutes=5)
    await backend.ensure_running("bob", role="default", spec=spec)
    await duration.record_start("bob", container_name="dsh-user-bob", role="default")
    await store.touch("bob")

    clock.advance(minutes=5)
    # Full at 2/2: carol's launch must evict alice (oldest active), keep bob running.
    await backend.ensure_running("carol", role="default", spec=spec)
    await duration.record_start("carol", container_name="dsh-user-carol", role="default")

    assert engine.store["dsh-user-alice"].attrs["State"]["Status"] == "exited"
    assert engine.store["dsh-user-bob"].attrs["State"]["Status"] == "running"
    assert engine.store["dsh-user-carol"].attrs["State"]["Status"] == "running"
    assert "dsh-home-alice" in engine.volume_store
    assert backend.lru_evictions_total == 1

    async with database.session_factory() as session:
        alice_run = (
            await session.execute(select(ContainerRun).where(ContainerRun.user_id == "alice"))
        ).scalar_one()
        assert alice_run.stop_reason == "lru_evict"
        assert alice_run.stopped_at is not None

    entries = await audit.recent(limit=5)
    assert any(e.action == "container.stop" and e.target == "alice" and "reason=lru_evict" in (e.detail or "") for e in entries)


async def test_lru_fail_closed_skips_busy_or_unknown_and_raises_when_all_busy(
    tmp_path: Path, database: Database
) -> None:
    await database.migrate()
    busy_hosts: set[str] = set()
    unknown_hosts: set[str] = set()

    def handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        if host in unknown_hosts:
            return httpx.Response(500, json={"error": "boom"})
        return _session_list_response(running=host in busy_hosts)

    backend, engine, _tracker, store, _duration, _audit, clock = _build_lru_rig(
        tmp_path, database, max_running=2, probe_handler=handler
    )
    spec = _make_spec()

    alice_ep = await backend.ensure_running("alice", role="default", spec=spec)
    await store.touch("alice")
    clock.advance(minutes=5)
    bob_ep = await backend.ensure_running("bob", role="default", spec=spec)
    await store.touch("bob")
    clock.advance(minutes=5)

    # Oldest (alice) is busy -> skip alice and evict bob instead.
    busy_hosts.add(alice_ep.host)
    carol_ep = await backend.ensure_running("carol", role="default", spec=spec)
    assert engine.store["dsh-user-alice"].attrs["State"]["Status"] == "running"
    assert engine.store["dsh-user-bob"].attrs["State"]["Status"] == "exited"
    assert backend.lru_evictions_total == 1

    # Now both alice (busy) and carol (unknown) are unsafe -> must Fail-Closed with CapacityError.
    unknown_hosts.add(carol_ep.host)
    with pytest.raises(CapacityError):
        await backend.ensure_running("dave", role="default", spec=spec)
    assert engine.store["dsh-user-alice"].attrs["State"]["Status"] == "running"
    assert engine.store["dsh-user-carol"].attrs["State"]["Status"] == "running"
    assert "dsh-user-dave" not in engine.store


async def test_lru_skips_in_flight_changed_and_locked_candidates_without_deadlock(
    tmp_path: Path, database: Database
) -> None:
    await database.migrate()
    store_holder: dict[str, InMemoryStateStore] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        # Simulate activity landing mid-probe for bob.
        if req.url.host == bob_ep.host:
            store_holder["store"]._active["bob"] = START + timedelta(minutes=99)
        return _session_list_response(running=False)

    backend, engine, _tracker, store, _duration, _audit, clock = _build_lru_rig(
        tmp_path, database, max_running=3, probe_handler=handler
    )
    store_holder["store"] = store
    spec = _make_spec()

    await backend.ensure_running("alice", role="default", spec=spec)
    await store.touch("alice")
    clock.advance(minutes=2)
    bob_ep = await backend.ensure_running("bob", role="default", spec=spec)
    await store.touch("bob")
    clock.advance(minutes=2)
    await backend.ensure_running("carol", role="default", spec=spec)
    await store.touch("carol")
    clock.advance(minutes=2)

    # Hold alice's per-user lock and give bob an active in-flight / mid-probe change:
    # dave must skip alice (locked) and bob (CHANGED) without deadlocking and evict carol!
    async with backend._lock("alice"):
        await asyncio.wait_for(
            backend.ensure_running("dave", role="default", spec=spec), timeout=2.0
        )

    assert engine.store["dsh-user-alice"].attrs["State"]["Status"] == "running"
    assert engine.store["dsh-user-bob"].attrs["State"]["Status"] == "running"
    assert engine.store["dsh-user-carol"].attrs["State"]["Status"] == "exited"
    assert engine.store["dsh-user-dave"].attrs["State"]["Status"] == "running"


async def test_lru_evicts_idle_container_with_open_stream_but_skips_active_request(
    tmp_path: Path, database: Database
) -> None:
    await database.migrate()
    backend, engine, _tracker, store, _duration, _audit, clock = _build_lru_rig(
        tmp_path, database, max_running=2
    )
    spec = _make_spec()

    await backend.ensure_running("alice", role="default", spec=spec)
    await store.touch("alice")
    assert store.try_acquire("alice")  # blocking request keeps alice protected

    clock.advance(minutes=5)
    await backend.ensure_running("bob", role="default", spec=spec)
    await store.touch("bob")
    assert store.try_acquire("bob")
    store.convert_to_stream("bob")  # open idle WS/SSE stream does not block LRU

    clock.advance(minutes=35)
    await backend.ensure_running("carol", role="default", spec=spec)

    assert engine.store["dsh-user-alice"].attrs["State"]["Status"] == "running"
    assert engine.store["dsh-user-bob"].attrs["State"]["Status"] == "exited"
    assert engine.store["dsh-user-carol"].attrs["State"]["Status"] == "running"
    assert backend.lru_evictions_total == 1


# --- 4. Static MCP rows, per-user rendering, and preset_hash -----------------


def test_static_mcp_rows_and_per_user_patch_isolation(tmp_path: Path) -> None:
    presets = tmp_path / "presets"
    _write_preset(presets, "default")
    manager = PresetManager(presets)
    loaded = manager.load("default")

    patch = render_cordis_patch(
        loaded.preset,
        llm_base_url=PROXY_URL,
        companion_mcps=[
            CompanionMcpSpec(
                slot="fs",
                url="http://gateway.internal:8080/internal/mcp/companion/alice/fs",
                headers={"X-OpenHarness-User": "alice"},
            )
        ],
    )
    docs = yaml.load(patch, Loader=_JsLoader)
    by_id = {entry["id"]: entry for entry in docs if "id" in entry}
    assert "mcp-manager" not in by_id

    insert = next(entry["insert"] for entry in docs if "insert" in entry)
    assert [row["id"] for row in insert] == [
        "mcp-platform-corp-kb",
        "mcp-companion-fs",
        "plugin-market",
        "ui-plugin-market",
    ]
    assert insert[0]["config"]["serverName"] == "platform-corp-kb"
    assert insert[0]["config"]["startupTimeoutMs"] == 4000
    assert insert[1]["config"]["serverName"] == "companion-fs"
    assert insert[1]["config"]["startupTimeoutMs"] == 4000
    assert (
        "Authorization: !!js \"'Bearer ' + process.env.OPENHARNESS_COMPANION_TOKEN\""
        in patch
    )
    assert "disabled: !!js \"!ctx.get('profileContext')\"" in patch

    # Authorization header must not be supplied literally on CompanionMcpSpec.
    with pytest.raises(ValidationError, match="Authorization"):
        CompanionMcpSpec(
            slot="fs",
            url="http://gateway.internal:8080/internal/mcp/companion/alice/fs",
            headers={"Authorization": "Bearer secret"},
        )

    injector = PresetInjector(manager, tmp_path / "rendered")
    with pytest.raises(ValueError, match="user_id"):
        injector.render(
            "default",
            companion_mcps=[
                CompanionMcpSpec(
                    slot="fs",
                    url="http://gateway.internal:8080/internal/mcp/companion/alice/fs",
                )
            ],
        )

    alice_spec = injector.render_for_user(
        "default",
        "alice",
        companion_mcps=[
            CompanionMcpSpec(
                slot="fs",
                url="http://gateway.internal:8080/internal/mcp/companion/alice/fs",
            )
        ],
    )
    bob_spec = injector.render_for_user("default", "bob")
    assert Path(alice_spec.patch_path) == (tmp_path / "rendered" / "users" / "alice" / "cordis.patch.yml").resolve()
    assert Path(bob_spec.patch_path) == (tmp_path / "rendered" / "users" / "bob" / "cordis.patch.yml").resolve()
    assert "companion/alice/fs" in alice_spec.patch_yaml
    assert "companion/alice/fs" not in bob_spec.patch_yaml
    assert alice_spec.preset_hash != bob_spec.preset_hash


async def test_preset_hash_change_replaces_stopped_shell_preserving_volume(
    tmp_path: Path, database: Database
) -> None:
    await database.migrate()
    presets = tmp_path / "presets"
    preset_dir = _write_preset(presets, "default")
    injector = PresetInjector(PresetManager(presets), tmp_path / "rendered")
    backend, engine, *_ = _build_lru_rig(tmp_path, database)

    spec_v1 = injector.render_for_user("default", "alice")
    await backend.ensure_running("alice", role="default", spec=spec_v1)
    assert engine.store["dsh-user-alice"].attrs["Config"]["Labels"][PRESET_HASH_LABEL] == spec_v1.preset_hash
    await backend.stop("alice")

    # Same preset -> warm wake without replacing shell.
    await backend.ensure_running("alice", role="default", spec=spec_v1)
    assert engine.removals == []
    await backend.stop("alice")

    # Mutate a skill file -> preset_hash changes -> stopped shell is replaced, volume kept.
    (preset_dir / "skills" / "corp-hello" / "SKILL.md").write_text("# Corp Hello v2\n", encoding="utf-8")
    spec_v2 = injector.render_for_user("default", "alice")
    assert spec_v2.preset_hash != spec_v1.preset_hash
    assert spec_v2.preset_hash == compute_preset_hash(spec_v2.patch_yaml, preset_dir / "skills")

    await backend.ensure_running("alice", role="default", spec=spec_v2)
    assert engine.removals == [("dsh-user-alice", False, False)]
    assert engine.store["dsh-user-alice"].attrs["Config"]["Labels"][PRESET_HASH_LABEL] == spec_v2.preset_hash
    assert "dsh-home-alice" in engine.volume_store


async def test_overview_exposes_duration_preset_hash_and_lru_count(
    tmp_path: Path, database: Database
) -> None:
    await database.migrate()
    presets = tmp_path / "presets"
    _write_preset(presets, "default")
    clock = _Clock()
    engine = _FakeEngine(clock)
    store = InMemoryStateStore(clock=clock)
    transport = httpx.MockTransport(lambda _req: _session_list_response(running=False))
    probe = SessionProbe(
        _FakeCookies(),
        client=httpx.AsyncClient(transport=transport, trust_env=False),
    )
    tracker = ActivityTracker(store, probe, clock=clock)
    cfg = Settings(
        data_dir=tmp_path,
        presets_dir=presets,
        allow_insecure_cookies=True,
        max_running_containers=2,
    )
    backend = DockerBackend(
        cfg,
        client_factory=lambda _t: engine,
        readiness=lambda _ep: asyncio.sleep(0, result=True),
        secrets=lambda name: KEY if name == KEY_ENV else None,
        poll_interval=0.005,
        gateway_secret=GATEWAY_SECRET,
    )
    app = create_app(
        cfg,
        database=database,
        runtime=backend,
        state_store=store,
        session_probe=probe,
        activity=tracker,
        preset_injector=PresetInjector(PresetManager(presets), tmp_path / "rendered"),
    )

    try:
        async with app.router.lifespan_context(app):
            auth: LocalDBAuth = app.state.auth
            await auth.create_user(username="admin", password="admin-password-1", role="default", is_admin=True)
            await auth.create_user(username="alice", password="alice-password-1", role="default")
            await auth.create_user(username="bob", password="bob-password-1", role="default")

            transport_asgi = ASGITransport(app=app)
            async with AsyncClient(transport=transport_asgi, base_url="http://testserver") as client:
                # Alice launches and runs for 5 minutes.
                r = await client.post(
                    "/login",
                    json={"username": "alice", "password": "alice-password-1"},
                    headers={"origin": "http://testserver"},
                )
                assert r.status_code == 200
                assert (
                    await client.post("/api/me/container/launch", headers={"origin": "http://testserver"})
                ).status_code == 200
                clock.advance(minutes=5)

                # Bob launches and runs for 2 minutes.
                assert (
                    await client.post(
                        "/login",
                        json={"username": "bob", "password": "bob-password-1"},
                        headers={"origin": "http://testserver"},
                    )
                ).status_code == 200
                assert (
                    await client.post("/api/me/container/launch", headers={"origin": "http://testserver"})
                ).status_code == 200
                clock.advance(minutes=2)

                # Admin launches -> evicts alice (LRU) -> admin takes the 2nd slot.
                assert (
                    await client.post(
                        "/login",
                        json={"username": "admin", "password": "admin-password-1"},
                        headers={"origin": "http://testserver"},
                    )
                ).status_code == 200
                assert (
                    await client.post("/api/me/container/launch", headers={"origin": "http://testserver"})
                ).status_code == 200
                clock.advance(minutes=1)

                overview = await client.get("/api/admin/overview")
                assert overview.status_code == 200
                body = overview.json()
                assert body["lru_evictions_total"] == 1
                by_user = {item["user_id"]: item for item in body["containers"]}
                assert by_user["alice"]["state"] == "exited"
                assert by_user["alice"]["current_run_seconds"] is None
                assert by_user["alice"]["total_run_seconds"] == 420  # 5m + 2m before eviction
                assert by_user["bob"]["state"] == "running"
                assert by_user["bob"]["current_run_seconds"] == 180
                assert by_user["bob"]["total_run_seconds"] == 180
                assert by_user["admin"]["current_run_seconds"] == 60
                assert by_user["admin"]["preset_hash"]
    finally:
        await probe.aclose()
