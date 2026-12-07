"""Container run interval persistence in SQLite ``container_runs``.

Tracks start/stop intervals across cold launches, user restarts, idle sleeps,
LRU evictions, role changes, and gateway restart reconciliation so the ops view
can display both current continuous runtime and historical cumulative runtime.

Stays free of ``docker``, ``app.proxy``, and ``app.routes`` so routes and the
reaper can consume it without violating layering rules.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.database import Database, as_utc
from app.db.models import ContainerRun
from app.runtime.base import ManagedContainer

logger = logging.getLogger(__name__)

_REASON_MAX = 32
_CONTAINER_NAME_MAX = 128
_ROLE_MAX = 64


def _to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _to_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class UserDurationStats:
    """Aggregated current + historical container runtime for one user."""

    user_id: str
    current_run_started_at: datetime | None
    current_run_seconds: int | None
    total_run_seconds: int
    run_count: int


@dataclass(frozen=True, slots=True)
class ReconcileDurationReport:
    """How many open ``container_runs`` intervals reconcile opened or closed."""

    opened: int = 0
    closed: int = 0


def _aggregate_rows(
    user_id: str, rows: Sequence[ContainerRun], now_utc: datetime
) -> UserDurationStats:
    total_seconds = 0
    current_started: datetime | None = None
    for row in rows:
        started = as_utc(row.started_at)
        if started is None:
            continue
        if row.stopped_at is None:
            ended = now_utc
            if current_started is None or started > current_started:
                current_started = started
        else:
            ended = as_utc(row.stopped_at) or started
        total_seconds += max(0, int((ended - started).total_seconds()))

    current_seconds = (
        max(0, int((now_utc - current_started).total_seconds()))
        if current_started is not None
        else None
    )
    return UserDurationStats(
        user_id=user_id,
        current_run_started_at=current_started,
        current_run_seconds=current_seconds,
        total_run_seconds=total_seconds,
        run_count=len(rows),
    )


class RunDurationStore:
    """SQLite-backed interval ledger for ``container_runs``."""

    def __init__(
        self,
        database: Database,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = database
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now_utc(self, now: datetime | None = None) -> datetime:
        return _to_aware_utc(now if now is not None else self._clock())

    async def record_start(
        self,
        user_id: str,
        *,
        container_name: str,
        role: str | None,
        started_at: datetime | None = None,
        force_new: bool = False,
    ) -> bool:
        """Open a run interval for ``user_id``.

        Idempotent when an open row with the same ``container_name`` and ``role``
        already exists (unless ``force_new=True``). Returns ``True`` if a new row
        was inserted.
        """
        ts = _to_naive_utc(self._now_utc(started_at))
        clipped_name = container_name[:_CONTAINER_NAME_MAX]
        clipped_role = role[:_ROLE_MAX] if role is not None else None
        async with self._db.session_factory() as session:
            open_rows = (
                await session.scalars(
                    select(ContainerRun)
                    .where(ContainerRun.user_id == user_id, ContainerRun.stopped_at.is_(None))
                    .order_by(ContainerRun.id.desc())
                )
            ).all()

            if (
                not force_new
                and open_rows
                and open_rows[0].container_name == clipped_name
                and open_rows[0].role == clipped_role
            ):
                # The newest row is the one kept; an older duplicate (two
                # writers raced) ends where that begins instead of beside it.
                kept_from = _to_naive_utc(as_utc(open_rows[0].started_at) or _to_aware_utc(ts))
                for dup in open_rows[1:]:
                    dup_start = _to_naive_utc(as_utc(dup.started_at) or _to_aware_utc(ts))
                    dup.stopped_at = max(dup_start, kept_from)
                    dup.stop_reason = "reconcile"
                if len(open_rows) > 1:
                    await session.commit()
                return False

            for row in open_rows:
                row_start = _to_naive_utc(as_utc(row.started_at) or _to_aware_utc(ts))
                row.stopped_at = max(ts, row_start)
                row.stop_reason = "reconcile"

            session.add(
                ContainerRun(
                    user_id=user_id,
                    container_name=clipped_name,
                    role=clipped_role,
                    started_at=ts,
                )
            )
            await session.commit()
            return True

    async def record_stop(
        self,
        user_id: str,
        *,
        reason: str,
        stopped_at: datetime | None = None,
    ) -> int:
        """Close every open run interval for ``user_id``. Returns rows closed."""
        ts = _to_naive_utc(self._now_utc(stopped_at))
        clipped_reason = reason[:_REASON_MAX]
        async with self._db.session_factory() as session:
            open_rows = (
                await session.scalars(
                    select(ContainerRun).where(
                        ContainerRun.user_id == user_id, ContainerRun.stopped_at.is_(None)
                    )
                )
            ).all()
            if not open_rows:
                return 0
            for row in open_rows:
                row_start = _to_naive_utc(as_utc(row.started_at) or _to_aware_utc(ts))
                row.stopped_at = max(ts, row_start)
                row.stop_reason = clipped_reason
            await session.commit()
            return len(open_rows)

    async def reconcile(
        self,
        containers: Sequence[ManagedContainer],
        *,
        now: datetime | None = None,
    ) -> ReconcileDurationReport:
        """Align open ``container_runs`` intervals with the engine's live container list."""
        now_aware = self._now_utc(now)
        ts = _to_naive_utc(now_aware)
        running_by_user = {c.user_id: c for c in containers if c.running}
        all_by_user = {c.user_id: c for c in containers}
        # A paused container is still alive: its interval stays open, so that
        # unpausing does not open a second one over the same minutes.
        alive = {c.user_id for c in containers if c.running or c.state == "paused"}

        opened = 0
        closed = 0
        async with self._db.session_factory() as session:
            open_rows = (
                await session.scalars(
                    select(ContainerRun)
                    .where(ContainerRun.stopped_at.is_(None))
                    .order_by(ContainerRun.id.desc())
                )
            ).all()
            grouped: dict[str, list[ContainerRun]] = defaultdict(list)
            for row in open_rows:
                grouped[row.user_id].append(row)

            for uid, rows in grouped.items():
                if uid not in alive:
                    container = all_by_user.get(uid)
                    cand_stop = (
                        _to_naive_utc(_to_aware_utc(container.finished_at))
                        if container is not None and container.finished_at is not None
                        else ts
                    )
                    for row in rows:
                        row_start = _to_naive_utc(as_utc(row.started_at) or now_aware)
                        row.stopped_at = max(cand_stop, row_start)
                        row.stop_reason = "reconcile"
                        closed += 1
                else:
                    # A launch and a pass can race and each open one row. The
                    # newest is kept; an older one ends where that begins.
                    kept_from = _to_naive_utc(as_utc(rows[0].started_at) or now_aware)
                    for dup in rows[1:]:
                        dup_start = _to_naive_utc(as_utc(dup.started_at) or now_aware)
                        dup.stopped_at = max(dup_start, kept_from)
                        dup.stop_reason = "reconcile"
                        closed += 1

            for uid, container in running_by_user.items():
                if uid not in grouped:
                    start_dt = _to_naive_utc(
                        _to_aware_utc(container.started_at or container.created_at or now_aware)
                    )
                    session.add(
                        ContainerRun(
                            user_id=uid,
                            container_name=container.name[:_CONTAINER_NAME_MAX],
                            role=container.role[:_ROLE_MAX] if container.role is not None else None,
                            started_at=start_dt,
                        )
                    )
                    opened += 1

            if opened or closed:
                await session.commit()

        return ReconcileDurationReport(opened=opened, closed=closed)

    async def summary_for_user(
        self, user_id: str, *, now: datetime | None = None
    ) -> UserDurationStats:
        now_utc = self._now_utc(now)
        async with self._db.session_factory() as session:
            rows = (
                await session.scalars(
                    select(ContainerRun).where(ContainerRun.user_id == user_id)
                )
            ).all()
        return _aggregate_rows(user_id, rows, now_utc)

    async def summary_all(
        self, *, now: datetime | None = None
    ) -> dict[str, UserDurationStats]:
        now_utc = self._now_utc(now)
        async with self._db.session_factory() as session:
            rows = (await session.scalars(select(ContainerRun))).all()
        grouped: dict[str, list[ContainerRun]] = defaultdict(list)
        for row in rows:
            grouped[row.user_id].append(row)
        return {
            uid: _aggregate_rows(uid, user_rows, now_utc)
            for uid, user_rows in grouped.items()
        }


async def safe_record_start(
    store: RunDurationStore | None,
    user_id: str,
    *,
    container_name: str,
    role: str | None,
    started_at: datetime | None = None,
    force_new: bool = False,
) -> bool:
    """Non-raising ``record_start`` wrapper for lifecycle call sites."""
    if store is None:
        return False
    try:
        return await store.record_start(
            user_id,
            container_name=container_name,
            role=role,
            started_at=started_at,
            force_new=force_new,
        )
    except Exception as exc:  # noqa: BLE001 — duration telemetry must not break container launch
        logger.warning("duration record_start failed user=%s: %s", user_id, type(exc).__name__)
        return False


async def safe_record_stop(
    store: RunDurationStore | None,
    user_id: str,
    *,
    reason: str,
    stopped_at: datetime | None = None,
) -> int:
    """Non-raising ``record_stop`` wrapper for lifecycle call sites."""
    if store is None:
        return 0
    try:
        return await store.record_stop(user_id, reason=reason, stopped_at=stopped_at)
    except Exception as exc:  # noqa: BLE001 — duration telemetry must not break container stop
        logger.warning("duration record_stop failed user=%s: %s", user_id, type(exc).__name__)
        return 0


async def safe_reconcile_durations(
    store: RunDurationStore | None,
    containers: Sequence[ManagedContainer],
    *,
    now: datetime | None = None,
) -> ReconcileDurationReport:
    """Non-raising ``reconcile`` wrapper for the background reaper."""
    if store is None:
        return ReconcileDurationReport()
    try:
        return await store.reconcile(containers, now=now)
    except Exception as exc:  # noqa: BLE001 — duration reconcile must not break reaper reconcile
        logger.warning("duration reconcile failed: %s", type(exc).__name__)
        return ReconcileDurationReport()
