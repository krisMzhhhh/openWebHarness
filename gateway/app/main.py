"""FastAPI entry — settings, SQLite, health probes, and the auth / runtime slots.

Run locally (from ``gateway/``)::

    uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8080
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI

from app.auth.base import AuthProvider
from app.auth.local_db import LocalDBAuth
from app.auth.session import SameOriginMiddleware, SessionStore
from app.config import Settings, get_settings
from app.db.database import Database, create_database, init_db
from app.routes import auth as auth_routes
from app.routes import health
from app.runtime.base import RuntimeBackend
from app.runtime.docker_probe import DockerProbe

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    database: Database | None = None,
    docker_ping: Callable[[], Awaitable[None]] | None = None,
    auth: AuthProvider | None = None,
    sessions: SessionStore | None = None,
    runtime: RuntimeBackend | None = None,
) -> FastAPI:
    """Application factory.

    Tests inject a temp database, a fake Docker ping, or a fake ``AuthProvider``.
    When ``auth`` is omitted, lifespan builds ``LocalDBAuth`` and bootstraps
    the admin account if both bootstrap settings are present.

    A ``runtime`` backend brings its own ``/readyz`` probe; an explicit
    ``docker_ping`` still wins, and with neither a standalone probe is used.
    """

    cfg = settings or get_settings()
    owns_database = database is None
    injected_auth = auth

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = database or create_database(cfg.database_url)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        if cfg.presets_dir is not None:
            cfg.presets_dir.mkdir(parents=True, exist_ok=True)

        await db.create_all()
        init_db(db)
        app.state.database = db
        if injected_auth is None:
            local = LocalDBAuth(db, cfg)
            await local.warmup()
            await local.bootstrap_admin()
            app.state.auth = local
        else:
            app.state.auth = injected_auth
        logger.info(
            "gateway ready data_dir=%s max_body_mb=%s cookie_secure=%s",
            cfg.data_dir,
            cfg.max_body_mb,
            cfg.cookie_secure,
        )
        try:
            yield
        finally:
            if runtime is not None:
                await runtime.aclose()
            if owns_database:
                await db.dispose()

    app = FastAPI(
        title="OpenWebHarness Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.sessions = sessions or SessionStore(timedelta(days=cfg.session_ttl_days))
    app.state.auth = injected_auth
    app.state.runtime = runtime
    if docker_ping is not None:
        app.state.docker_ping = docker_ping
    elif runtime is not None:
        app.state.docker_ping = runtime.ping
    else:
        app.state.docker_ping = DockerProbe(
            call_timeout=cfg.readyz_timeout_seconds, base_url=cfg.docker_host
        )
    app.add_middleware(SameOriginMiddleware)
    app.include_router(health.router)
    app.include_router(auth_routes.router)
    return app
