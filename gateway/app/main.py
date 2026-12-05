"""FastAPI entry — Layer 1 wires Settings, SQLite, and health probes only.

Run locally (from ``gateway/``)::

    uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8080
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import Settings, get_settings
from app.db.database import Database, create_database, init_db
from app.routes import health
from app.runtime.docker_probe import DockerProbe

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    database: Database | None = None,
    docker_ping: Callable[[], Awaitable[None]] | None = None,
) -> FastAPI:
    """Application factory (tests inject a temp DB / fake docker ping)."""

    cfg = settings or get_settings()
    owns_database = database is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = database or create_database(cfg.database_url)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        if cfg.presets_dir is not None:
            cfg.presets_dir.mkdir(parents=True, exist_ok=True)

        await db.create_all()
        init_db(db)
        app.state.database = db
        logger.info(
            "gateway ready data_dir=%s max_body_mb=%s cookie_secure=%s",
            cfg.data_dir,
            cfg.max_body_mb,
            cfg.cookie_secure,
        )
        try:
            yield
        finally:
            if owns_database:
                await db.dispose()

    app = FastAPI(
        title="OpenWebHarness Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    # Tests inject a fake; Layer 4 will inject the RuntimeBackend's probe.
    app.state.docker_ping = docker_ping or DockerProbe(
        call_timeout=cfg.readyz_timeout_seconds
    )
    app.include_router(health.router)
    return app
