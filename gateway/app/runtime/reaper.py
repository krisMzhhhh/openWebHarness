"""``Reaper`` — the background loop that retires containers nobody is using.

Three rules, all keyed by container labels (never by a logged-in principal):

1. Idle sleep. A running container whose last activity is older than
   ``IDLE_STOP_MINUTES`` is put to sleep — but only with no request in flight,
   and only after ``POST /api/session/list`` positively reports no running
   task (Fail-Closed, see ``activity.py``). The personal volume stays; the
   next visit starts the same shell in seconds.
2. Shell removal. A stopped shell older than ``STOPPED_REMOVE_HOURS`` is
   removed, volume kept. The next visit rebuilds it on the current image and
   role preset, which is also how an upgrade reaches an idle user.
3. Startup reconcile. On every start the gateway adopts each managed container
   it has never seen into the activity clock, so none outlives the sweep: a
   restarted gateway leaves no zombie behind.

The reaper reaches the engine and the per-user state only through
``RuntimeBackend`` and ``ActivityTracker`` (which wraps ``StateStore``), and
never enters the proxy's forwarding path. It also prunes ``AuditLog`` rows
past ``AUDIT_RETENTION_DAYS``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.audit import AuditStore
from app.config import Settings
from app.runtime.activity import ActivityTracker, IdleVerdict
from app.runtime.base import BackendError, ManagedContainer, RuntimeBackend
from app.runtime.docker_probe import retrieve_exception
from app.runtime.duration import (
    RunDurationStore,
    safe_reconcile_durations,
)
from app.runtime.safe_sleep import SafeSleepOutcome, safe_sleep_container

logger = logging.getLogger(__name__)

# ``paused`` / ``restarting`` / ``removing`` are left alone: they are rare, and
# neither "sleep an idle container" nor "drop an old shell" describes them.
_REAPABLE_SHELL_STATES = frozenset({"exited", "created", "dead"})
_AUDIT_PRUNE_EVERY = timedelta(hours=1)
_KEPT_BECAUSE = {
    IdleVerdict.BUSY: "a session is still running",
    IdleVerdict.UNKNOWN: "session/list probe inconclusive",
    IdleVerdict.IN_FLIGHT: "a request is in flight",
    IdleVerdict.CHANGED: "activity arrived during the probe",
}


@dataclass(slots=True)
class SweepReport:
    """What one pass did. User ids only: the reaper never sees a principal."""

    adopted: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    # Idle candidates that a running task, an inconclusive probe or a request
    # racing the probe kept alive.
    skipped: int = 0
    errors: int = 0


class Reaper:
    """Runs ``sweep`` every ``interval`` and keeps what it did for the ops view."""

    def __init__(
        self,
        runtime: RuntimeBackend,
        tracker: ActivityTracker,
        settings: Settings,
        *,
        audit: AuditStore | None = None,
        duration: RunDurationStore | None = None,
        interval_seconds: float | None = None,
    ) -> None:
        interval = (
            settings.reaper_interval_seconds if interval_seconds is None else interval_seconds
        )
        if interval <= 0:
            raise ValueError("interval_seconds must be > 0")
        self._runtime = runtime
        self._tracker = tracker
        self._audit = audit
        self._duration = duration
        self._interval = interval
        self._idle_after = timedelta(minutes=settings.idle_stop_minutes)
        self._remove_after = timedelta(hours=settings.stopped_remove_hours)
        self._retention = timedelta(days=settings.audit_retention_days)
        self._duration_retention = timedelta(days=settings.container_runs_retention_days)
        # Shown by the ops view next to the live numbers.
        self._policy: dict[str, object] = {
            "interval_seconds": self._interval,
            "idle_stop_minutes": settings.idle_stop_minutes,
            "stopped_remove_hours": settings.stopped_remove_hours,
            "audit_retention_days": settings.audit_retention_days,
            "container_runs_retention_days": settings.container_runs_retention_days,
        }
        self._task: asyncio.Task[None] | None = None
        self._last_sweep: SweepReport | None = None
        self._last_sweep_at: datetime | None = None
        # Set when the loop itself dies, so the ops view can say why it stopped.
        self._error: str | None = None
        self._stopped_total = 0
        self._removed_total = 0

    # --- loop -----------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Launch the loop on the running event loop. Calling it twice starts nothing new."""
        if self.running:
            return
        task = asyncio.create_task(self.run(), name="openharness-reaper")
        # The loop outlives whoever started it; never leave its end unretrieved.
        task.add_done_callback(retrieve_exception)
        self._task = task

    async def aclose(self) -> None:
        """Cancel the loop and wait for it. A pass cut short mid-stop is finished by the next start."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 — a crashed loop must not break shutdown
            self._error = self._error or type(exc).__name__
            logger.warning("reaper loop had ended with %s", type(exc).__name__)

    async def run(self) -> None:
        logger.info(
            "reaper started interval=%ss idle_after=%sm remove_after=%sh",
            self._policy["interval_seconds"],
            self._policy["idle_stop_minutes"],
            self._policy["stopped_remove_hours"],
        )
        try:
            await self._guarded(self.reconcile, "reconcile")
            await self.prune_audit()
            await self.prune_durations()
            next_prune = self._tracker.now() + _AUDIT_PRUNE_EVERY
            while True:
                await self._guarded(self.sweep, "sweep")
                await asyncio.sleep(self._interval)
                if self._tracker.now() >= next_prune:
                    await self.prune_audit()
                    await self.prune_durations()
                    next_prune = self._tracker.now() + _AUDIT_PRUNE_EVERY
        except asyncio.CancelledError:
            pass  # shutdown: ``aclose`` cancelled this task
        except Exception as exc:  # noqa: BLE001 — a dead loop must be visible, not a silent exit
            # Every step already swallows its own errors, so this is a fault in
            # the loop itself. Until the gateway restarts nothing gets retired.
            self._error = type(exc).__name__
            logger.error("reaper loop crashed (%s); no container will be retired", self._error)
        finally:
            logger.info("reaper loop ended")

    async def _guarded(self, step: Callable[[], Awaitable[object]], name: str) -> None:
        try:
            await step()
        except Exception as exc:  # noqa: BLE001 — one failing pass must not end the loop
            # BackendError messages never carry tokens; anything else is named by type only.
            shown = exc if isinstance(exc, BackendError) else type(exc).__name__
            logger.warning("reaper %s failed: %s", name, shown)

    # --- the three rules -------------------------------------------------------

    async def reconcile(self) -> int:
        """Adopt every running container this process has never seen. Returns how many."""
        try:
            containers = await self._runtime.list_managed()
        except BackendError as exc:
            logger.warning("reaper reconcile could not list containers: %s", exc)
            return 0
        adopted = 0
        for container in containers:
            if container.running and await self._tracker.idle_for(container.user_id) is None:
                await self._tracker.adopt(container.user_id)
                adopted += 1
        if adopted:
            logger.info("reaper adopted %d container(s) unknown to this process", adopted)
            await self._record(action="reaper.reconcile", target=None, detail=f"adopted={adopted}")
        await safe_reconcile_durations(self._duration, containers, now=self._tracker.now())
        return adopted

    async def sweep(self) -> SweepReport:
        """One pass over every managed container."""
        report = SweepReport()
        try:
            containers = await self._runtime.list_managed()
        except BackendError as exc:
            # Recorded like any other pass: the ops view must show that this
            # one failed rather than repeat an older, healthy result.
            report.errors += 1
            logger.warning("reaper sweep could not list containers: %s", exc)
            containers = []
        else:
            # A container can stop without the gateway doing it (crash, OOM,
            # an operator's stop). Only the engine knows when, so the run
            # intervals follow it on every pass. A failed listing leaves them
            # alone: an empty list would read as "nothing is running".
            await safe_reconcile_durations(
                self._duration, containers, now=self._tracker.now()
            )
        for container in containers:
            try:
                if container.running:
                    await self._sleep_if_idle(container, report)
                elif container.state in _REAPABLE_SHELL_STATES:
                    await self._remove_if_stale(container, report)
            except BackendError as exc:
                report.errors += 1
                logger.warning("reaper could not retire user=%s: %s", container.user_id, exc)
            except Exception as exc:  # noqa: BLE001 — one bad container must not end the pass
                report.errors += 1
                logger.warning(
                    "reaper could not retire user=%s: %s", container.user_id, type(exc).__name__
                )
        self._last_sweep = report
        self._last_sweep_at = self._tracker.now()
        return report

    async def prune_audit(self) -> int:
        """Delete audit rows older than ``AUDIT_RETENTION_DAYS``. Returns how many went."""
        if self._audit is None:
            return 0
        try:
            count = await self._audit.prune(before=self._tracker.now() - self._retention)
        except Exception as exc:  # noqa: BLE001 — retention is housekeeping, never fatal
            logger.warning("reaper could not prune the audit log: %s", type(exc).__name__)
            return 0
        if count:
            logger.info("reaper pruned %d audit row(s) past retention", count)
        return count

    async def prune_durations(self) -> int:
        """Delete closed ``container_runs`` rows older than ``CONTAINER_RUNS_RETENTION_DAYS``."""
        if self._duration is None:
            return 0
        try:
            count = await self._duration.prune(before=self._tracker.now() - self._duration_retention)
        except Exception as exc:  # noqa: BLE001 — retention is housekeeping, never fatal
            logger.warning("reaper could not prune container runs: %s", type(exc).__name__)
            return 0
        if count:
            logger.info("reaper pruned %d closed container_runs row(s) past retention", count)
        return count

    def status(self) -> dict[str, object]:
        """JSON-ready state for the ops view."""
        last = self._last_sweep
        last_sweep: dict[str, object] | None = None
        if last is not None:
            last_sweep = {
                "adopted": len(last.adopted),
                "stopped": len(last.stopped),
                "removed": len(last.removed),
                "skipped": last.skipped,
                "errors": last.errors,
            }
        at = self._last_sweep_at
        return {
            "running": self.running,
            "error": self._error,
            **self._policy,
            "last_sweep_at": at.isoformat() if at is not None else None,
            "last_sweep": last_sweep,
            "stopped_total": self._stopped_total,
            "removed_total": self._removed_total,
            "activity": self._tracker.snapshot(),
        }

    def attach_audit(self, audit: AuditStore) -> None:
        """Hand over the audit trail when the database only opens at lifespan time."""
        self._audit = audit

    def attach_duration(self, duration: RunDurationStore) -> None:
        """Hand over the duration ledger when the database opens at lifespan time."""
        self._duration = duration

    # --- rule details ----------------------------------------------------------

    async def _sleep_if_idle(self, container: ManagedContainer, report: SweepReport) -> None:
        user_id = container.user_id
        idle = await self._tracker.idle_for(user_id)
        if idle is None:
            # Never seen by this process: a gateway restart, or a container
            # started outside the gateway. Adopt it with a full idle window
            # rather than judge it on no data.
            await self._tracker.adopt(user_id)
            report.adopted.append(user_id)
            return
        result = await safe_sleep_container(
            self._runtime,
            self._tracker,
            user_id,
            reason="idle",
            audit=self._audit,
            duration=self._duration,
            min_idle=self._idle_after,
        )
        if result.outcome is SafeSleepOutcome.STOPPED:
            report.stopped.append(user_id)
            self._stopped_total += 1
            minutes = (result.idle_for or timedelta(0)) // timedelta(minutes=1)
            logger.info("reaper put container to sleep user=%s idle_minutes=%d", user_id, minutes)
        elif result.verdict is not None and not result.verdict.idle:
            report.skipped += 1
            # Busy is the feature working. Inconclusive means the gateway can
            # no longer read DSH's answer, which an operator should hear about.
            logger.log(
                logging.WARNING if result.verdict is IdleVerdict.UNKNOWN else logging.INFO,
                "reaper kept container user=%s: %s",
                user_id,
                _KEPT_BECAUSE[result.verdict],
            )

    async def _remove_if_stale(self, container: ManagedContainer, report: SweepReport) -> None:
        user_id = container.user_id
        # A shell that never ran (``created``) has no FinishedAt: age it from creation.
        since = container.finished_at or container.created_at
        if since is None:
            return  # cannot age it, so it stays: removal is the irreversible half
        age = self._tracker.now() - since
        if age < self._remove_after:
            return
        await self._runtime.remove(user_id)
        await self._tracker.removed(user_id)
        report.removed.append(user_id)
        self._removed_total += 1
        hours = age // timedelta(hours=1)
        logger.info("reaper removed stopped shell user=%s stopped_hours=%d", user_id, hours)
        await self._record(
            action="container.remove",
            target=user_id,
            detail=f"reason=stopped_too_long stopped_hours={hours}",
        )

    async def _record(self, *, action: str, target: str | None, detail: str | None) -> None:
        if self._audit is None:
            return
        try:
            await self._audit.record(action=action, target=target, detail=detail)
        except Exception as exc:  # noqa: BLE001 — a lost row must not undo a finished retirement
            logger.warning("reaper could not write audit action=%s: %s", action, type(exc).__name__)
