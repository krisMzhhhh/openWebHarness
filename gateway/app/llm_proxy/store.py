"""SQLite persistence, async background writer, and quota checks for LLM metering."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import case, delete, func, select

from app.db.database import Database, as_utc
from app.db.models import LlmUsageEvent, TokenQuota

logger = logging.getLogger(__name__)

VALID_QUOTA_SCOPES = frozenset({"role", "user"})
# ``status_code`` of rows booked without a usage figure, tokens unknown and booked as 0:
# 499 — the client went away before the answer ended (disconnect, Stop, drain deadline);
# 502 — the upstream side gave no figure (stream broke, or a 2xx answer without ``usage``).
UNMETERED_CLIENT_STATUS = 499
UNMETERED_UPSTREAM_STATUS = 502
UNMETERED_STATUS_CODES = (UNMETERED_CLIENT_STATUS, UNMETERED_UPSTREAM_STATUS)
VALID_SORT_FIELDS = frozenset(
    {
        "created_at",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "latency_ms",
    }
)
_BATCH_SIZE = 64
_FLUSH_SENTINEL = object()


@dataclass(frozen=True, slots=True)
class UsageRecord:
    """One LLM request ready for the ledger.

    Carries the upstream's figures when it gave any; otherwise zeros plus one
    of ``UNMETERED_STATUS_CODES``, so that a request is never simply missing.
    """

    user_id: str
    role: str
    source_type: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    total_tokens: int
    latency_ms: int
    status_code: int
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class QuotaPolicy:
    """Stored row in ``token_quotas``."""

    scope_type: str
    scope_key: str
    daily_limit_tokens: int | None
    monthly_limit_tokens: int | None
    updated_by: str | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class EffectiveQuota:
    """Merged quota limits for a user (user override beats role default per field)."""

    daily_limit_tokens: int | None
    monthly_limit_tokens: int | None
    daily_source: str | None
    monthly_source: str | None


@dataclass(frozen=True, slots=True)
class QuotaCheckResult:
    """Pre-flight quota check outcome."""

    allowed: bool
    exceeded_period: str | None
    limit_tokens: int | None
    used_tokens: int
    daily_used: int
    monthly_used: int
    effective: EffectiveQuota


@dataclass(frozen=True, slots=True)
class UsageSummary:
    """Aggregated token counters."""

    request_count: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    total_tokens: int
    unmetered_count: int = 0


@dataclass(frozen=True, slots=True)
class GroupedUsage:
    """Usage bucket grouped by role, model, or user."""

    key: str
    request_count: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    total_tokens: int


@dataclass(frozen=True, slots=True)
class UsageEventRow:
    """Single row from ``llm_usage_events``."""

    id: int
    user_id: str
    role: str
    source_type: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    total_tokens: int
    latency_ms: int
    status_code: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class UsageQueryResult:
    """Result payload for ``query_usage``."""

    summary: UsageSummary
    by_role: list[GroupedUsage]
    by_model: list[GroupedUsage]
    by_user: list[GroupedUsage]
    items: list[UsageEventRow]


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _validate_limit(value: int | None, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer or null")
    return value


def _to_policy(row: TokenQuota) -> QuotaPolicy:
    return QuotaPolicy(
        scope_type=row.scope_type,
        scope_key=row.scope_key,
        daily_limit_tokens=row.daily_limit_tokens,
        monthly_limit_tokens=row.monthly_limit_tokens,
        updated_by=row.updated_by,
        updated_at=as_utc(row.updated_at) or datetime.now(timezone.utc),
    )


class LlmUsageStore:
    """Async usage ledger & quota repository backed by ``llm_usage_events`` / ``token_quotas``."""

    def __init__(
        self,
        database: Database,
        *,
        clock: Callable[[], datetime] | None = None,
        utc_offset_hours: int = 0,
        max_queue_size: int = 10_000,
    ) -> None:
        self._db = database
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._utc_offset = timedelta(hours=utc_offset_hours)
        self._queue: asyncio.Queue[UsageRecord | object] = asyncio.Queue(maxsize=max_queue_size)
        self._pending_by_user: dict[str, Counter[date]] = {}
        self._usage_lock = asyncio.Lock()
        self._writer_task: asyncio.Task[int] | None = None
        self._direct_tasks: set[asyncio.Task[None]] = set()
        self._flushing = False

    def _now_utc(self) -> datetime:
        dt = self._clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _ensure_writer(self) -> None:
        if self._writer_task is None or self._writer_task.done():
            self._writer_task = asyncio.create_task(self._writer_loop())

    def _pending_day(self, record: UsageRecord) -> date | None:
        if record.source_type != "user" or record.total_tokens <= 0 or record.created_at is None:
            return None
        return (_to_naive_utc(record.created_at) + self._utc_offset).date()

    def _add_pending(self, record: UsageRecord) -> None:
        day = self._pending_day(record)
        if day is not None:
            self._pending_by_user.setdefault(record.user_id, Counter())[day] += record.total_tokens

    def _release_pending(self, records: list[UsageRecord]) -> None:
        for record in records:
            day = self._pending_day(record)
            pending = self._pending_by_user.get(record.user_id)
            if day is None or pending is None:
                continue
            pending[day] -= record.total_tokens
            if pending[day] <= 0:
                del pending[day]
            if not pending:
                self._pending_by_user.pop(record.user_id, None)

    def _to_orm(self, record: UsageRecord) -> LlmUsageEvent:
        created = _to_naive_utc(record.created_at) if record.created_at else _to_naive_utc(self._now_utc())
        return LlmUsageEvent(
            user_id=record.user_id,
            role=record.role,
            source_type=record.source_type,
            model=record.model[:128],
            prompt_tokens=max(0, record.prompt_tokens),
            completion_tokens=max(0, record.completion_tokens),
            cached_tokens=max(0, record.cached_tokens),
            total_tokens=max(0, record.total_tokens),
            latency_ms=max(0, record.latency_ms),
            status_code=record.status_code,
            created_at=created,
        )

    async def _persist_batch(self, batch: list[UsageRecord]) -> int:
        if not batch:
            return 0
        try:
            async with self._usage_lock, self._db.session_factory() as session:
                session.add_all([self._to_orm(item) for item in batch])
                await session.commit()
            return len(batch)
        except Exception as exc:  # noqa: BLE001 — writer loop must stay resilient
            logger.error(
                "failed to persist llm usage batch count=%d exc=%s",
                len(batch),
                type(exc).__name__,
            )
            return 0
        finally:
            self._release_pending(batch)

    async def _write_direct_and_release(self, record: UsageRecord) -> None:
        await self._persist_batch([record])

    async def _writer_loop(self) -> int:
        written = 0
        while True:
            first = await self._queue.get()
            if first is _FLUSH_SENTINEL:
                self._queue.task_done()
                break
            assert isinstance(first, UsageRecord)
            batch: list[UsageRecord] = [first]
            stop_after = False
            while len(batch) < _BATCH_SIZE:
                try:
                    nxt = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if nxt is _FLUSH_SENTINEL:
                    self._queue.task_done()
                    stop_after = True
                    break
                assert isinstance(nxt, UsageRecord)
                batch.append(nxt)

            written += await self._persist_batch(batch)
            for _ in batch:
                self._queue.task_done()
            if stop_after:
                break
        return written

    def enqueue_usage(self, record: UsageRecord) -> None:
        """Schedule asynchronous persistence while immediately accounting pending tokens."""
        stamped = (
            record
            if record.created_at is not None
            else UsageRecord(
                user_id=record.user_id,
                role=record.role,
                source_type=record.source_type,
                model=record.model,
                prompt_tokens=record.prompt_tokens,
                completion_tokens=record.completion_tokens,
                cached_tokens=record.cached_tokens,
                total_tokens=record.total_tokens,
                latency_ms=record.latency_ms,
                status_code=record.status_code,
                created_at=self._now_utc(),
            )
        )
        self._add_pending(stamped)
        if not self._flushing:
            self._ensure_writer()
            try:
                self._queue.put_nowait(stamped)
                return
            except asyncio.QueueFull:
                logger.warning("llm usage queue full; falling back to direct async insert")
        task = asyncio.create_task(self._write_direct_and_release(stamped))
        self._direct_tasks.add(task)
        task.add_done_callback(self._direct_tasks.discard)

    async def record_usage_now(self, record: UsageRecord) -> None:
        """Directly persist one usage event (primarily for tests)."""
        async with self._db.session_factory() as session:
            session.add(self._to_orm(record))
            await session.commit()

    async def flush(self, timeout: float = 3.0) -> int:
        """Drain queued usage events to SQLite within ``timeout`` seconds."""
        self._flushing = True
        flushed = 0
        try:
            pending_direct = list(self._direct_tasks)
            if self._writer_task is None and self._queue.empty() and not pending_direct:
                return 0
            try:
                async with asyncio.timeout(timeout):
                    if self._writer_task is not None:
                        await self._queue.put(_FLUSH_SENTINEL)
                        flushed += await self._writer_task
                    if pending_direct:
                        await asyncio.gather(*pending_direct, return_exceptions=True)
                        flushed += len(pending_direct)
            except TimeoutError:
                logger.warning("llm usage flush timed out after %.2fs", timeout)
                if self._writer_task is not None and not self._writer_task.done():
                    self._writer_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._writer_task
            finally:
                self._writer_task = None
        finally:
            self._flushing = False
        return flushed

    async def get_effective_quota(self, user_id: str, role: str) -> EffectiveQuota:
        """Resolve effective daily/monthly limits (user override wins per field)."""
        async with self._db.session_factory() as session:
            rows = (
                await session.scalars(
                    select(TokenQuota).where(
                        ((TokenQuota.scope_type == "user") & (TokenQuota.scope_key == user_id))
                        | ((TokenQuota.scope_type == "role") & (TokenQuota.scope_key == role))
                    )
                )
            ).all()

        user_row = next((r for r in rows if r.scope_type == "user"), None)
        role_row = next((r for r in rows if r.scope_type == "role"), None)

        daily_limit: int | None = None
        daily_source: str | None = None
        if user_row is not None and user_row.daily_limit_tokens is not None:
            daily_limit = user_row.daily_limit_tokens
            daily_source = "user"
        elif role_row is not None and role_row.daily_limit_tokens is not None:
            daily_limit = role_row.daily_limit_tokens
            daily_source = "role"

        monthly_limit: int | None = None
        monthly_source: str | None = None
        if user_row is not None and user_row.monthly_limit_tokens is not None:
            monthly_limit = user_row.monthly_limit_tokens
            monthly_source = "user"
        elif role_row is not None and role_row.monthly_limit_tokens is not None:
            monthly_limit = role_row.monthly_limit_tokens
            monthly_source = "role"

        return EffectiveQuota(
            daily_limit_tokens=daily_limit,
            monthly_limit_tokens=monthly_limit,
            daily_source=daily_source,
            monthly_source=monthly_source,
        )

    def quota_window_starts(self, now: datetime | None = None) -> tuple[datetime, datetime]:
        """Aware UTC instants at which the current quota day and month began.

        A quota day begins at midnight in ``utc_offset_hours``, the zone the
        quota counts in, which need not be the gateway clock's own zone.
        """
        utc_now = now.astimezone(timezone.utc) if now is not None else self._now_utc()
        local_now = utc_now + self._utc_offset
        local_day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        local_month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return local_day_start - self._utc_offset, local_month_start - self._utc_offset

    async def get_usage_totals(
        self,
        user_id: str,
        *,
        now: datetime | None = None,
    ) -> tuple[int, int]:
        """Return ``(daily_used_tokens, monthly_used_tokens)`` including pending unflushed tokens."""
        day_start, month_start = self.quota_window_starts(now)
        day_start_naive = _to_naive_utc(day_start)
        month_start_naive = _to_naive_utc(month_start)
        quota_day = (day_start_naive + self._utc_offset).date()
        quota_month = (month_start_naive + self._utc_offset).date()
        # Read the ledger and pending totals together so a committing batch
        # cannot be counted twice or fall between the two reads.
        async with self._usage_lock, self._db.session_factory() as session:
            row = (
                await session.execute(
                    select(
                        func.coalesce(
                            func.sum(
                                case(
                                    (
                                        LlmUsageEvent.created_at >= day_start_naive,
                                        LlmUsageEvent.total_tokens,
                                    ),
                                    else_=0,
                                )
                            ),
                            0,
                        ),
                        func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
                    ).where(
                        LlmUsageEvent.user_id == user_id,
                        LlmUsageEvent.source_type == "user",
                        LlmUsageEvent.created_at >= month_start_naive,
                    )
                )
            ).one()
            daily_used, monthly_used = int(row[0] or 0), int(row[1] or 0)
            pending = self._pending_by_user.get(user_id)
            if pending:
                for day, tokens in pending.items():
                    if day >= quota_day:
                        daily_used += tokens
                    if day >= quota_month:
                        monthly_used += tokens
        return daily_used, monthly_used

    async def check_quota(
        self,
        user_id: str,
        role: str,
        *,
        now: datetime | None = None,
    ) -> QuotaCheckResult:
        """Evaluate whether ``user_id`` is within daily and monthly token quotas."""
        effective = await self.get_effective_quota(user_id, role)
        if effective.daily_limit_tokens is None and effective.monthly_limit_tokens is None:
            return QuotaCheckResult(
                allowed=True,
                exceeded_period=None,
                limit_tokens=None,
                used_tokens=0,
                daily_used=0,
                monthly_used=0,
                effective=effective,
            )

        daily_used, monthly_used = await self.get_usage_totals(user_id, now=now)
        if effective.daily_limit_tokens is not None and daily_used >= effective.daily_limit_tokens:
            return QuotaCheckResult(
                allowed=False,
                exceeded_period="daily",
                limit_tokens=effective.daily_limit_tokens,
                used_tokens=daily_used,
                daily_used=daily_used,
                monthly_used=monthly_used,
                effective=effective,
            )
        if (
            effective.monthly_limit_tokens is not None
            and monthly_used >= effective.monthly_limit_tokens
        ):
            return QuotaCheckResult(
                allowed=False,
                exceeded_period="monthly",
                limit_tokens=effective.monthly_limit_tokens,
                used_tokens=monthly_used,
                daily_used=daily_used,
                monthly_used=monthly_used,
                effective=effective,
            )
        return QuotaCheckResult(
            allowed=True,
            exceeded_period=None,
            limit_tokens=None,
            used_tokens=0,
            daily_used=daily_used,
            monthly_used=monthly_used,
            effective=effective,
        )

    async def list_quotas(self) -> list[QuotaPolicy]:
        async with self._db.session_factory() as session:
            rows = (
                await session.scalars(
                    select(TokenQuota).order_by(TokenQuota.scope_type.asc(), TokenQuota.scope_key.asc())
                )
            ).all()
        return [_to_policy(row) for row in rows]

    async def upsert_quota(
        self,
        scope_type: str,
        scope_key: str,
        *,
        daily_limit_tokens: int | None,
        monthly_limit_tokens: int | None,
        updated_by: str | None = None,
    ) -> QuotaPolicy:
        if scope_type not in VALID_QUOTA_SCOPES:
            raise ValueError("scope_type must be 'role' or 'user'")
        clean_key = scope_key.strip()
        if not clean_key or len(clean_key) > 64:
            raise ValueError("scope_key must be 1..64 characters")
        daily = _validate_limit(daily_limit_tokens, "daily_limit_tokens")
        monthly = _validate_limit(monthly_limit_tokens, "monthly_limit_tokens")
        now_naive = _to_naive_utc(self._now_utc())

        async with self._db.session_factory() as session:
            existing = (
                await session.scalars(
                    select(TokenQuota).where(
                        TokenQuota.scope_type == scope_type,
                        TokenQuota.scope_key == clean_key,
                    )
                )
            ).first()
            if existing is None:
                row = TokenQuota(
                    scope_type=scope_type,
                    scope_key=clean_key,
                    daily_limit_tokens=daily,
                    monthly_limit_tokens=monthly,
                    updated_by=updated_by,
                    updated_at=now_naive,
                )
                session.add(row)
            else:
                existing.daily_limit_tokens = daily
                existing.monthly_limit_tokens = monthly
                existing.updated_by = updated_by
                existing.updated_at = now_naive
                row = existing
            await session.commit()
            await session.refresh(row)
        return _to_policy(row)

    async def delete_quota(self, scope_type: str, scope_key: str) -> bool:
        if scope_type not in VALID_QUOTA_SCOPES:
            raise ValueError("scope_type must be 'role' or 'user'")
        async with self._db.session_factory() as session:
            result = await session.execute(
                delete(TokenQuota).where(
                    TokenQuota.scope_type == scope_type,
                    TokenQuota.scope_key == scope_key,
                )
            )
            await session.commit()
        return int(result.rowcount or 0) > 0

    async def query_usage(
        self,
        *,
        user_id: str | None = None,
        role: str | None = None,
        model: str | None = None,
        source_type: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        sort_by: str = "created_at",
        limit: int = 50,
        offset: int = 0,
    ) -> UsageQueryResult:
        if sort_by not in VALID_SORT_FIELDS:
            raise ValueError(f"unsupported sort_by: {sort_by}")
        limit = max(1, min(limit, 500))
        offset = max(0, offset)

        conditions = []
        if user_id:
            conditions.append(LlmUsageEvent.user_id == user_id)
        if role:
            conditions.append(LlmUsageEvent.role == role)
        if model:
            conditions.append(LlmUsageEvent.model == model)
        if source_type:
            conditions.append(LlmUsageEvent.source_type == source_type)
        if start is not None:
            conditions.append(LlmUsageEvent.created_at >= _to_naive_utc(start))
        if end is not None:
            conditions.append(LlmUsageEvent.created_at <= _to_naive_utc(end))

        sort_col = getattr(LlmUsageEvent, sort_by)

        async with self._db.session_factory() as session:
            summary_row = (
                await session.execute(
                    select(
                        func.count(LlmUsageEvent.id),
                        func.coalesce(func.sum(LlmUsageEvent.prompt_tokens), 0),
                        func.coalesce(func.sum(LlmUsageEvent.completion_tokens), 0),
                        func.coalesce(func.sum(LlmUsageEvent.cached_tokens), 0),
                        func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
                        func.coalesce(
                            func.sum(
                                case(
                                    (LlmUsageEvent.status_code.in_(UNMETERED_STATUS_CODES), 1),
                                    else_=0,
                                )
                            ),
                            0,
                        ),
                    ).where(*conditions)
                )
            ).one()

            async def _group_by(col: object) -> list[GroupedUsage]:
                rows = (
                    await session.execute(
                        select(
                            col,
                            func.count(LlmUsageEvent.id),
                            func.coalesce(func.sum(LlmUsageEvent.prompt_tokens), 0),
                            func.coalesce(func.sum(LlmUsageEvent.completion_tokens), 0),
                            func.coalesce(func.sum(LlmUsageEvent.cached_tokens), 0),
                            func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0),
                        )
                        .where(*conditions)
                        .group_by(col)
                        .order_by(
                            func.coalesce(func.sum(LlmUsageEvent.total_tokens), 0).desc(),
                            col.asc(),
                        )
                    )
                ).all()
                return [
                    GroupedUsage(
                        key=str(r[0]),
                        request_count=int(r[1] or 0),
                        prompt_tokens=int(r[2] or 0),
                        completion_tokens=int(r[3] or 0),
                        cached_tokens=int(r[4] or 0),
                        total_tokens=int(r[5] or 0),
                    )
                    for r in rows
                ]

            by_role = await _group_by(LlmUsageEvent.role)
            by_model = await _group_by(LlmUsageEvent.model)
            by_user = await _group_by(LlmUsageEvent.user_id)

            event_rows = (
                await session.scalars(
                    select(LlmUsageEvent)
                    .where(*conditions)
                    .order_by(sort_col.desc(), LlmUsageEvent.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
            ).all()

        return UsageQueryResult(
            summary=UsageSummary(
                request_count=int(summary_row[0] or 0),
                prompt_tokens=int(summary_row[1] or 0),
                completion_tokens=int(summary_row[2] or 0),
                cached_tokens=int(summary_row[3] or 0),
                total_tokens=int(summary_row[4] or 0),
                unmetered_count=int(summary_row[5] or 0),
            ),
            by_role=by_role,
            by_model=by_model,
            by_user=by_user,
            items=[
                UsageEventRow(
                    id=row.id,
                    user_id=row.user_id,
                    role=row.role,
                    source_type=row.source_type,
                    model=row.model,
                    prompt_tokens=row.prompt_tokens,
                    completion_tokens=row.completion_tokens,
                    cached_tokens=row.cached_tokens,
                    total_tokens=row.total_tokens,
                    latency_ms=row.latency_ms,
                    status_code=row.status_code,
                    created_at=as_utc(row.created_at) or datetime.now(timezone.utc),
                )
                for row in event_rows
            ],
        )
