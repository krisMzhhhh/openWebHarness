"""Single shared Fail-Closed safe-sleep decision and execution helper.

Used by the background ``Reaper``, full-capacity LRU eviction, admin role-change
sleep, and Layer 13a controlled container operations so all callers enforce the
exact same concurrency, clock, and ``POST /api/session/list`` guards.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from app.audit import AuditStore, record_audit
from app.runtime.activity import ActivityTracker, IdleVerdict
from app.runtime.base import RuntimeBackend
from app.runtime.duration import RunDurationStore, safe_record_stop


class SafeSleepOutcome(Enum):
    """Result of ``check_safe_to_sleep`` / ``safe_sleep_container``."""

    STOPPED = "stopped"
    NOT_RUNNING = "not_running"
    NOT_IDLE_YET = "not_idle_yet"
    IN_FLIGHT = "in_flight"
    BUSY = "busy"
    UNKNOWN = "unknown"
    CHANGED = "changed"


_VERDICT_TO_OUTCOME: dict[IdleVerdict, SafeSleepOutcome] = {
    IdleVerdict.IN_FLIGHT: SafeSleepOutcome.IN_FLIGHT,
    IdleVerdict.BUSY: SafeSleepOutcome.BUSY,
    IdleVerdict.UNKNOWN: SafeSleepOutcome.UNKNOWN,
    IdleVerdict.CHANGED: SafeSleepOutcome.CHANGED,
}


@dataclass(frozen=True, slots=True)
class SafeCheckResult:
    """Outcome of checking whether a running container is safe to sleep."""

    safe: bool
    outcome: SafeSleepOutcome | None
    last_active_before: datetime | None = None
    idle_for: timedelta | None = None
    verdict: IdleVerdict | None = None


@dataclass(frozen=True, slots=True)
class SafeSleepResult:
    """Outcome of a safe-sleep attempt."""

    outcome: SafeSleepOutcome
    idle_for: timedelta | None = None
    verdict: IdleVerdict | None = None


async def check_safe_to_sleep(
    runtime: RuntimeBackend,
    tracker: ActivityTracker,
    user_id: str,
    *,
    min_idle: timedelta | None = None,
) -> SafeCheckResult:
    """Check whether ``user_id``'s container is running and Fail-Closed idle."""
    idle = await tracker.idle_for(user_id)
    if min_idle is not None and (idle is None or idle < min_idle):
        return SafeCheckResult(False, SafeSleepOutcome.NOT_IDLE_YET, idle_for=idle)
    if tracker.active_requests(user_id) > 0:
        return SafeCheckResult(False, SafeSleepOutcome.IN_FLIGHT, idle_for=idle)

    before = await tracker.last_active(user_id)
    endpoint = await runtime.get_endpoint(user_id)
    if endpoint is None:
        return SafeCheckResult(
            False, SafeSleepOutcome.NOT_RUNNING, last_active_before=before, idle_for=idle
        )

    idle = await tracker.idle_for(user_id)
    if min_idle is not None and (idle is None or idle < min_idle):
        return SafeCheckResult(
            False, SafeSleepOutcome.NOT_IDLE_YET, last_active_before=before, idle_for=idle
        )
    if tracker.active_requests(user_id) > 0:
        return SafeCheckResult(
            False, SafeSleepOutcome.IN_FLIGHT, last_active_before=before, idle_for=idle
        )

    verdict = await tracker.confirm_idle(user_id, endpoint)
    if not verdict.idle:
        outcome = _VERDICT_TO_OUTCOME.get(verdict, SafeSleepOutcome.UNKNOWN)
        return SafeCheckResult(
            False,
            outcome,
            last_active_before=before,
            idle_for=idle,
            verdict=verdict,
        )

    idle = await tracker.idle_for(user_id)
    if await tracker.last_active(user_id) != before or tracker.active_requests(user_id) > 0:
        return SafeCheckResult(
            False,
            SafeSleepOutcome.CHANGED,
            last_active_before=before,
            idle_for=idle,
        )
    if min_idle is not None and (idle is None or idle < min_idle):
        return SafeCheckResult(
            False,
            SafeSleepOutcome.NOT_IDLE_YET,
            last_active_before=before,
            idle_for=idle,
        )
    return SafeCheckResult(True, None, last_active_before=before, idle_for=idle, verdict=verdict)


async def safe_sleep_container(
    runtime: RuntimeBackend,
    tracker: ActivityTracker,
    user_id: str,
    *,
    reason: str,
    actor: str | None = None,
    audit: AuditStore | None = None,
    duration: RunDurationStore | None = None,
    handshake: Any = None,
    min_idle: timedelta | None = None,
    audit_action: str = "container.stop",
    audit_detail: str | None = None,
) -> SafeSleepResult:
    """Stop ``user_id``'s container only after Fail-Closed idle confirmation."""
    check = await check_safe_to_sleep(runtime, tracker, user_id, min_idle=min_idle)
    if not check.safe:
        assert check.outcome is not None
        return SafeSleepResult(
            outcome=check.outcome,
            idle_for=check.idle_for,
            verdict=check.verdict,
        )

    await runtime.stop(user_id)
    runtime.invalidate_ready(user_id)
    if handshake is not None:
        handshake.invalidate(user_id)
    await tracker.stopped(user_id)
    await safe_record_stop(duration, user_id, reason=reason, stopped_at=tracker.now())
    if audit is not None:
        if audit_detail is not None:
            detail = audit_detail
        elif min_idle is not None and check.idle_for is not None:
            minutes = check.idle_for // timedelta(minutes=1)
            detail = f"reason={reason} idle_minutes={minutes}"
        else:
            detail = f"reason={reason}"
        await record_audit(
            audit,
            actor=actor,
            action=audit_action,
            target=user_id,
            detail=detail,
        )
    return SafeSleepResult(
        outcome=SafeSleepOutcome.STOPPED,
        idle_for=check.idle_for,
        verdict=check.verdict,
    )
