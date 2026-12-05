"""Liveness and readiness probes.

``/healthz`` must never touch DB or Docker (avoid orchestrator flap).
``/readyz`` runs the dependency checks concurrently under a single deadline
of ``readyz_timeout_seconds``. This module never imports ``docker``: the
default probe lives in ``app.runtime.docker_probe`` and is injected.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

Check = Callable[[], Awaitable[None]]


async def _run_checks(checks: dict[str, Check], timeout: float) -> dict[str, str | None]:
    """Run every check concurrently under one deadline.

    Returns a failure reason per check, or ``None`` when it passed. A check
    still running at the deadline is reported as ``TimeoutError``; asyncio
    cannot cancel the thread behind a blocking call, so probes must bound
    themselves too (see ``DockerProbe``).
    """
    reasons: dict[str, str | None] = {}

    async def run(name: str, check: Check) -> None:
        try:
            await check()
            reasons[name] = None
        except Exception as exc:  # noqa: BLE001 — readiness aggregates failures
            logger.warning("readyz check %s failed: %s: %s", name, type(exc).__name__, exc)
            reasons[name] = type(exc).__name__

    try:
        async with asyncio.timeout(timeout):
            await asyncio.gather(*(run(name, check) for name, check in checks.items()))
    except TimeoutError:
        for name in checks:
            if name not in reasons:
                logger.warning("readyz check %s timed out after %.1fs", name, timeout)
                reasons[name] = "TimeoutError"
    return reasons


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Process liveness — no I/O."""
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    """Bounded readiness: DB readable + Docker engine reachable."""
    state = request.app.state
    reasons: dict[str, str | None] = {}
    checks: dict[str, Check] = {}

    database = getattr(state, "database", None)
    if database is None:
        reasons["database"] = "not_configured"
    else:
        checks["database"] = database.ping

    docker_ping = getattr(state, "docker_ping", None)
    if docker_ping is None:
        reasons["docker"] = "not_configured"
    else:
        checks["docker"] = docker_ping

    reasons.update(await _run_checks(checks, state.settings.readyz_timeout_seconds))

    outcome = {name: "ok" if reason is None else "fail" for name, reason in reasons.items()}
    if any(reason is not None for reason in reasons.values()):
        return JSONResponse(status_code=503, content={"status": "not_ready", "checks": outcome})
    return JSONResponse(content={"status": "ready", "checks": outcome})
