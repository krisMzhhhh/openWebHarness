"""``AuditStore`` — the append-only operator audit trail in the ``AuditLog`` table.

Rows come from the admin routes (account changes), the launch path and the
reaper (container sleep, shell removal). The reaper prunes them once they are
older than ``AUDIT_RETENTION_DAYS``.

This is a slot beside ``AuthProvider`` and ``PresetInjector``: the composition
root builds it on the database and hands it to routes as ``app.state.audit``,
so ``routes/`` and ``proxy/`` keep their distance from ``app.db`` (AGENTS.md
red line 2, enforced by ``test_routes_do_not_import_the_user_table_or_docker``).

``detail`` is free text for humans. Callers put field names, reasons and
durations there — never a password, token or key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, select

from app.db.database import Database, as_utc
from app.db.models import AuditLog

logger = logging.getLogger(__name__)

AUDIT_PAGE_MAX = 200
_ACTION_MAX = 64
_TARGET_MAX = 255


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
                    action=action[:_ACTION_MAX],
                    target=target[:_TARGET_MAX] if target else None,
                    detail=detail,
                )
            )
            await session.commit()

    async def prune(self, *, before: datetime) -> int:
        """Delete every row created before ``before``. Returns how many went."""
        # The column holds naive UTC text on SQLite (see ``as_utc``), so the
        # cutoff is bound the same way rather than with its zone dropped silently.
        cutoff = before.astimezone(timezone.utc).replace(tzinfo=None)
        async with self._db.session_factory() as session:
            result = await session.execute(delete(AuditLog).where(AuditLog.created_at < cutoff))
            await session.commit()
        return int(result.rowcount or 0)

    async def recent(self, *, limit: int = 50, offset: int = 0) -> list[AuditEntry]:
        """Newest first."""
        limit = max(1, min(limit, AUDIT_PAGE_MAX))
        async with self._db.session_factory() as session:
            rows = (
                await session.scalars(
                    select(AuditLog).order_by(AuditLog.id.desc()).limit(limit).offset(max(0, offset))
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
