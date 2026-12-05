"""Liveness and readiness probes.

``/healthz`` must never touch DB or Docker (avoid orchestrator flap).
``/readyz`` runs bounded dependency checks within ``readyz_timeout_seconds``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

DockerPing = Callable[[], Awaitable[None]]


async def _default_docker_ping() -> None:
    """Best-effort docker engine / socket-proxy ping via docker-py in a thread."""

    def _ping() -> None:
        import docker  # local import: Layer 1 has no RuntimeBackend yet

        client = docker.from_env()
        try:
            if not client.ping():
                raise RuntimeError("docker ping returned false")
        finally:
            client.close()

    await asyncio.to_thread(_ping)


async def _check_with_timeout(
    name: str,
    coro_factory: Callable[[], Awaitable[Any]],
    timeout: float,
) -> str | None:
    try:
        await asyncio.wait_for(coro_factory(), timeout=timeout)
        return None
    except Exception as exc:  # noqa: BLE001 — readiness aggregates failures
        logger.warning("readyz check %s failed: %s", name, exc)
        return f"{name}: {exc.__class__.__name__}"


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Process liveness — no I/O."""
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    """Bounded readiness: DB readable + Docker engine reachable."""
    settings = request.app.state.settings
    timeout = settings.readyz_timeout_seconds
    database = getattr(request.app.state, "database", None)
    docker_ping: DockerPing = getattr(
        request.app.state,
        "docker_ping",
        _default_docker_ping,
    )

    checks: dict[str, str] = {}
    failures: list[str] = []

    if database is None:
        failures.append("database: not_initialized")
        checks["database"] = "fail"
    else:
        err = await _check_with_timeout("database", database.ping, timeout)
        if err:
            failures.append(err)
            checks["database"] = "fail"
        else:
            checks["database"] = "ok"

    err = await _check_with_timeout("docker", docker_ping, timeout)
    if err:
        failures.append(err)
        checks["docker"] = "fail"
    else:
        checks["docker"] = "ok"

    if failures:
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "checks": checks},
        )
    return JSONResponse(content={"status": "ready", "checks": checks})
