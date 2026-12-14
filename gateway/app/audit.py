"""``AuditStore`` — the append-only operator audit trail in the ``AuditLog`` table.

Rows come from the admin routes (account changes), the launch path and the
reaper (container sleep, shell removal). The reaper prunes them once they are
older than ``AUDIT_RETENTION_DAYS``, except permanent high-risk entries.

This is a slot beside ``AuthProvider`` and ``PresetInjector``: the composition
root builds it on the database and hands it to routes as ``app.state.audit``,
so ``routes/`` and ``proxy/`` keep their distance from ``app.db`` (AGENTS.md
red line 2, enforced by ``test_routes_never_import_docker`` and
``test_routes_and_proxy_never_reach_the_database_directly``).

``detail`` is free text for humans. Callers put field names, reasons and
durations there — never a password, token or key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, select

from app.db.database import Database, as_utc, to_naive_utc
from app.db.models import AuditLog

logger = logging.getLogger(__name__)

AUDIT_PAGE_MAX = 200
# Column widths: a longer ``action`` or ``target`` is cut, and the admin API refuses to filter on one.
AUDIT_ACTION_MAX = 64
AUDIT_TARGET_MAX = 255
# High-risk actions that survive periodic retention pruning permanently.
# Add future permanent actions here by exact action string.
HIGH_RISK_AUDIT_ACTIONS: frozenset[str] = frozenset({
    "volume.delete.requested", "volume.delete", "volume.delete.failed",
})


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """One audit row as the admin API shows it. ``created_at`` is aware UTC."""

    id: int
    actor_user_id: str | None
    action: str
    target: str | None
    detail: str | None
    created_at: datetime


class AuditStore:
    """Writes, prunes and reads ``audit_logs``. Never reads or writes ``users``."""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def record(
        self,
        *,
        action: str,
        actor: str | None = None,
        target: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Append one row. ``action`` and ``target`` are cut to the column widths."""
        async with self._db.session_factory() as session:
            session.add(
                AuditLog(
                    actor_user_id=actor,
                    action=action[:AUDIT_ACTION_MAX],
                    target=target[:AUDIT_TARGET_MAX] if target else None,
                    detail=detail,
                )
            )
            await session.commit()

    async def prune(self, *, before: datetime) -> int:
        """Delete non-high-risk audit rows created before ``before``. Returns how many went."""
        # The column holds naive UTC text on SQLite (see ``as_utc``), so the
        # cutoff is bound the same way rather than with its zone dropped silently.
        cutoff = to_naive_utc(before)
        async with self._db.session_factory() as session:
            result = await session.execute(
                delete(AuditLog).where(
                    AuditLog.created_at < cutoff,
                    AuditLog.action.not_in(HIGH_RISK_AUDIT_ACTIONS),
                )
            )
            await session.commit()
        return int(result.rowcount or 0)

    async def recent(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        action: str | None = None,
        target: str | None = None,
    ) -> list[AuditEntry]:
        """Newest first, narrowed to one exact ``action`` and/or one exact ``target`` when given.

        Neither column is indexed: a filtered read scans what retention left
        (``AUDIT_RETENTION_DAYS``), which is why the filters are exact.
        """
        limit = max(1, min(limit, AUDIT_PAGE_MAX))
        conditions = []
        if action:
            conditions.append(AuditLog.action == action)
        if target:
            conditions.append(AuditLog.target == target)
        async with self._db.session_factory() as session:
            rows = (
                await session.scalars(
                    select(AuditLog)
                    .where(*conditions)
                    .order_by(AuditLog.id.desc())
                    .limit(limit)
                    .offset(max(0, offset))
                )
            ).all()
        return [
            AuditEntry(
                id=row.id,
                actor_user_id=row.actor_user_id,
                action=row.action,
                target=row.target,
                detail=row.detail,
                created_at=as_utc(row.created_at) or datetime.now(timezone.utc),
            )
            for row in rows
        ]

    async def actions(self) -> list[str]:
        """Every ``action`` currently in the trail, alphabetically."""
        async with self._db.session_factory() as session:
            rows = (
                await session.scalars(
                    select(AuditLog.action).distinct().order_by(AuditLog.action.asc())
                )
            ).all()
        return list(rows)


async def record_audit(
    audit: AuditStore | None,
    *,
    action: str,
    actor: str | None = None,
    target: str | None = None,
    detail: str | None = None,
) -> bool:
    """Append for a caller whose real work is already done: logs instead of raising.

    A failed audit row must not turn a completed container launch or account
    change into an error response. Returns whether the row was written.
    """
    if audit is None:
        return False
    try:
        await audit.record(action=action, actor=actor, target=target, detail=detail)
    except Exception as exc:  # noqa: BLE001 — see the docstring
        logger.warning("audit write failed action=%s: %s", action, type(exc).__name__)
        return False
    return True
