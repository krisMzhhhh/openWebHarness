"""Unit tests for Layer 13a prerequisites: duration SQL aggregation/pruning,
high-risk audit preservation, secret redaction, shared safe-sleep, and v5 migration.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

from app.audit import AuditStore
from app.config import Settings
from app.db.database import Database, create_database, to_naive_utc
from app.db.migrations import LATEST_SCHEMA_VERSION
from app.db.models import AuditLog, ContainerRun, VolumeUsageCache
from app.presets.schemas import ContainerLaunchSpec
from app.redaction import redact_secrets
from app.runtime.activity import ActivityTracker, IdleVerdict, SessionProbe
from app.runtime.base import Endpoint, InMemoryStateStore, ManagedContainer, RuntimeBackend
from app.runtime.duration import RunDurationStore
from app.runtime.reaper import Reaper
from app.runtime.safe_sleep import SafeSleepOutcome, safe_sleep_container

START = datetime(2026, 12, 14, 8, 0, 0, tzinfo=timezone.utc)


class _Clock:
    def __init__(self, initial: datetime = START) -> None:
        self._now = initial

    def __call__(self) -> datetime:
        return self._now

    def advance(self, **delta: int) -> None:
        self._now += timedelta(**delta)


class _MiniRuntime(RuntimeBackend):
    def __init__(self) -> None:
        self.running: dict[str, Endpoint] = {}
        self.logs: dict[str, str] = {}
        self.stopped: list[str] = []
        self.invalidated: list[str] = []

    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        ep = Endpoint("127.0.0.1", 3080)
        self.running[user_id] = ep
        return ep

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        return self.running.get(user_id)

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        return self.running.get(user_id)

    def invalidate_ready(self, user_id: str) -> None:
        self.invalidated.append(user_id)

    async def read_tail_logs(self, user_id: str, lines: int = 2000) -> str:
        text_val = self.logs.get(user_id, "")
        return "\n".join(text_val.splitlines()[-lines:])

    async def stop(self, user_id: str) -> None:
        self.stopped.append(user_id)
        self.running.pop(user_id, None)

    async def remove(self, user_id: str) -> None:
        self.running.pop(user_id, None)

    async def list_managed(self) -> list[ManagedContainer]:
        return []

    async def ping(self) -> None:
        return None


class _FakeCookies:
    def __init__(self) -> None:
        self.invalidated: list[str] = []

    async def get_cookie(
        self,
        user_id: str,
        endpoint: Endpoint,
        authority_host: str,
        proto: str,
        *,
        stale_cookie: str | None = None,
    ) -> str:
        return "dsh-auth-sid=fake"

    def invalidate_entry(
        self, user_id: str, dial_authority: str, authority_host: str, proto: str
    ) -> None:
        pass

    def invalidate(self, user_id: str) -> None:
        self.invalidated.append(user_id)


async def test_duration_sql_aggregation_avoids_per_row_truncation_and_prunes_closed(
    database: Database,
) -> None:
    await database.migrate()
    clock = _Clock()
    store = RunDurationStore(database, clock=clock)

    # Empty user returns zeros cleanly.
    empty = await store.summary_for_user("nobody")
    assert (empty.total_run_seconds, empty.run_count, empty.current_run_seconds) == (0, 0, None)

    # Ten 0.5-second closed intervals should sum to 5s (not 0s from per-row int() truncation),
    # plus a negative-duration anomaly row clamped to 0, plus one active open row.
    async with database.session_factory() as session:
        t = to_naive_utc(START)
        for i in range(10):
            s = t + timedelta(seconds=i * 2)
            session.add(
                ContainerRun(
                    user_id="alice",
                    container_name="dsh-user-alice",
                    role="default",
                    started_at=s,
                    stopped_at=s + timedelta(milliseconds=500),
                    stop_reason="idle",
                )
            )
        # Old closed row (100 days before START + 10m).
        session.add(
            ContainerRun(
                user_id="alice",
                container_name="dsh-user-alice",
                role="default",
                started_at=t - timedelta(days=120),
                stopped_at=t - timedelta(days=100),
                stop_reason="idle",
            )
        )
        # Clock-skew negative row clamped to 0.
        session.add(
            ContainerRun(
                user_id="bob",
                container_name="dsh-user-bob",
                role="default",
                started_at=t + timedelta(minutes=5),
                stopped_at=t,
                stop_reason="idle",
            )
        )
        # Open row started 100 days ago (must NEVER be pruned while open).
        session.add(
            ContainerRun(
                user_id="carol",
                container_name="dsh-user-carol",
                role="default",
                started_at=t - timedelta(days=100),
                stopped_at=None,
            )
        )
        await session.commit()

    # Before prune: alice has 20 days (1728000s) + 5s = 1728005s across 11 runs.
    alice_before = await store.summary_for_user("alice")
    assert alice_before.total_run_seconds == 20 * 86400 + 5
    assert alice_before.run_count == 11
    bob_stats = await store.summary_for_user("bob")
    assert bob_stats.total_run_seconds == 0

    # Prune rows closed before START - 90 days.
    pruned = await store.prune(before=START - timedelta(days=90))
    assert pruned == 1

    all_after = await store.summary_all()
    assert all_after["alice"].total_run_seconds == 5
    assert all_after["alice"].run_count == 10
    # Carol's open row survived pruning even though started_at is 100 days old.
    assert all_after["carol"].run_count == 1
    assert all_after["carol"].current_run_seconds == 100 * 86400


async def test_rolling_window_clips_intervals_without_shortening_current_run(database: Database) -> None:
    await database.migrate()
    store = RunDurationStore(database, clock=_Clock())
    for uid in ("open", "closed", "old"):
        await store.record_start(uid, container_name=uid, role="default", started_at=START - timedelta(days=120))
    await store.record_stop("closed", reason="idle", stopped_at=START - timedelta(days=1))
    await store.record_stop("old", reason="idle", stopped_at=START - timedelta(days=90))
    stats = await store.summary_all(window_days=90)
    assert stats["closed"].total_run_seconds == 89 * 86400
    assert stats["open"].total_run_seconds == 90 * 86400
    assert stats["open"].current_run_seconds == 120 * 86400
    assert "old" not in stats
    assert (await store.summary_for_user("closed", window_days=7)).total_run_seconds == 6 * 86400


async def test_reaper_prunes_closed_container_runs(
    tmp_path: Path, database: Database
) -> None:
    await database.migrate()
    clock = _Clock()
    store = InMemoryStateStore(clock=clock)
    runtime = _MiniRuntime()
    cookies = _FakeCookies()
    import httpx

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={"type": "server-response", "result": {"ok": True, "value": {"items": []}}},
            )
        )
    )
    try:
        probe = SessionProbe(cookies, client=client)
        tracker = ActivityTracker(store, probe, clock=clock)
        dur = RunDurationStore(database, clock=clock)
        cfg = Settings(
            data_dir=tmp_path,
            allow_insecure_cookies=True,
            container_runs_retention_days=30,
            _env_file=None,
        )
        reaper = Reaper(runtime, tracker, cfg, duration=dur)
        assert reaper.status()["container_runs_retention_days"] == 30

        async with database.session_factory() as session:
            session.add(
                ContainerRun(
                    user_id="old",
                    container_name="dsh-user-old",
                    role="default",
                    started_at=to_naive_utc(START - timedelta(days=40)),
                    stopped_at=to_naive_utc(START - timedelta(days=35)),
                    stop_reason="idle",
                )
            )
            await session.commit()

        assert await reaper.prune_durations() == 1
        assert (await dur.summary_for_user("old")).run_count == 0
    finally:
        await client.aclose()


async def test_audit_prune_permanently_preserves_volume_delete(database: Database) -> None:
    await database.migrate()
    audit = AuditStore(database)
    old_ts = to_naive_utc(START - timedelta(days=60))
    recent_ts = to_naive_utc(START - timedelta(days=5))

    async with database.session_factory() as session:
        session.add_all(
            [
                AuditLog(
                    actor_user_id="admin1",
                    action="container.stop",
                    target="u1",
                    detail="reason=idle",
                    created_at=old_ts,
                ),
                AuditLog(
                    actor_user_id="admin1",
                    action="volume.delete",
                    target="u1",
                    detail="reason=offboard",
                    created_at=old_ts,
                ),
                AuditLog(
                    actor_user_id="admin1",
                    action="container.launch",
                    target="u2",
                    detail=None,
                    created_at=recent_ts,
                ),
            ]
        )
        await session.commit()

    pruned = await audit.prune(before=START - timedelta(days=30))
    assert pruned == 1
    remaining = await audit.recent(limit=20)
    assert [(row.action, row.target) for row in remaining] == [
        ("container.launch", "u2"),
        ("volume.delete", "u1"),
    ]


async def test_redact_secrets_and_read_redacted_tail_logs() -> None:
    raw = "\n".join(
        [
            "dsh web: http://127.0.0.1:3080/?token=secret-launch-tok-123",
            'headers: {"authorization": "Bearer abc.def.ghi", "cookie": "dsh-auth-sid=cookie123; __Host-openharness_session=sess999"}',
            'payload: {"token": "my-json-token", "api_key": "sk-1234567890"}',
            "env: owhc_comp_12345 owhl_v1.user.sig owht_tmpl_999",
        ]
    )
    cleaned = redact_secrets(raw)
    for secret in (
        "secret-launch-tok-123",
        "abc.def.ghi",
        "cookie123",
        "sess999",
        "my-json-token",
        "sk-1234567890",
        "owhc_comp_12345",
        "owhl_v1.user.sig",
        "owht_tmpl_999",
    ):
        assert secret not in cleaned

    rt = _MiniRuntime()
    rt.logs["alice"] = "line0\n" + ("中" * 80 + "\n") * 10 + "dsh web: http://x/?token=tok999"
    tail, truncated = await rt.read_redacted_tail_logs("alice", lines=50, max_bytes=200)
    assert truncated is True
    assert "tok999" not in tail
    assert len(tail.encode("utf-8")) <= 200
    assert tail.endswith("token=[REDACTED]")

    short_tail, short_trunc = await rt.read_redacted_tail_logs("alice", lines=1)
    assert short_trunc is False
    assert "tok999" not in short_tail


async def test_safe_sleep_container_enforces_fail_closed_and_invalidates_caches() -> None:
    import httpx

    clock = _Clock()
    store = InMemoryStateStore(clock=clock)
    rt = _MiniRuntime()
    cookies = _FakeCookies()
    rt.running["alice"] = Endpoint("127.0.0.1", 3080)
    await store.touch("alice")

    # Busy -> skips without stopping.
    busy_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "type": "server-response",
                    "result": {"ok": True, "value": {"items": [{"running": True}]}},
                },
            )
        )
    )
    try:
        tracker = ActivityTracker(store, SessionProbe(cookies, client=busy_client), clock=clock)
        res_busy = await safe_sleep_container(rt, tracker, "alice", reason="admin_sleep")
        assert res_busy.outcome is SafeSleepOutcome.BUSY
        assert rt.stopped == []
    finally:
        await busy_client.aclose()

    # Idle -> stops, invalidates ready + handshake cookies.
    idle_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "type": "server-response",
                    "result": {"ok": True, "value": {"items": [{"running": False}]}},
                },
            )
        )
    )
    try:
        handshake = _FakeCookies()
        tracker = ActivityTracker(store, SessionProbe(cookies, client=idle_client), clock=clock)
        res_ok = await safe_sleep_container(
            rt, tracker, "alice", reason="admin_sleep", handshake=handshake
        )
        assert res_ok.outcome is SafeSleepOutcome.STOPPED
        assert rt.stopped == ["alice"]
        assert rt.invalidated == ["alice"]
        assert cookies.invalidated == ["alice"]
        assert handshake.invalidated == ["alice"]
    finally:
        await idle_client.aclose()


async def test_migration_v5_volume_usage_cache_matches_orm(tmp_path: Path) -> None:
    db_path = tmp_path / "v5.db"
    db = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    try:
        assert await db.migrate() == LATEST_SCHEMA_VERSION == 5
        async with db.session_factory() as session:
            session.add(
                VolumeUsageCache(
                    user_id="alice",
                    volume_name="dsh-home-alice",
                    bytes_used=1234,
                    file_count=12,
                    fs_total_bytes=10000,
                    fs_free_bytes=8000,
                    scan_ms=42,
                    error=None,
                    scanned_at=to_naive_utc(START),
                )
            )
            await session.commit()
    finally:
        await db.dispose()

    conn = sqlite3.connect(db_path)
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(volume_usage_cache)").fetchall()]
        assert cols == [
            "user_id",
            "volume_name",
            "bytes_used",
            "file_count",
            "fs_total_bytes",
            "fs_free_bytes",
            "scan_ms",
            "error",
            "scanned_at",
        ]
    finally:
        conn.close()
