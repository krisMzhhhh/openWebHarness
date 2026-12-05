"""FastAPI entry — settings, SQLite, health probes, and the auth / runtime slots.

Run locally (from ``gateway/``)::

    uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8080
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
from fastapi import FastAPI

from app.auth.base import AuthProvider
from app.auth.local_db import LocalDBAuth
from app.auth.session import SameOriginMiddleware, SessionStore
from app.config import Settings, get_settings
from app.db.database import Database, create_database, init_db
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.proxy.handshake import HandshakeManager
from app.proxy.http_proxy import SSE_KEEPALIVE_SECONDS, HttpProxy
from app.proxy.ws_proxy import WsProxy
from app.routes import auth as auth_routes
from app.routes import health
from app.routes import portal as portal_routes
from app.routes import proxy as proxy_routes
from app.runtime.base import InMemoryStateStore, RuntimeBackend, StateStore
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
    state_store: StateStore | None = None,
    preset_injector: PresetInjector | None = None,
    proxy_http_client: httpx.AsyncClient | None = None,
    sse_keepalive_seconds: float = SSE_KEEPALIVE_SECONDS,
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
    store = state_store or InMemoryStateStore()
    presets_dir = cfg.presets_dir if cfg.presets_dir is not None else (cfg.data_dir / "presets")
    injector = preset_injector or PresetInjector(
        PresetManager(presets_dir), cfg.data_dir / "rendered"
    )
    owns_proxy_client = runtime is not None and proxy_http_client is None
    proxy_client: httpx.AsyncClient | None = None
    if runtime is not None:
        proxy_client = proxy_http_client or httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )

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
            if owns_proxy_client and proxy_client is not None:
                await proxy_client.aclose()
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
    app.state.state_store = store
    app.state.preset_injector = injector
    if runtime is not None and proxy_client is not None:
        handshake = HandshakeManager(runtime, proxy_client)
        app.state.handshake = handshake
        app.state.http_proxy = HttpProxy(
            cfg,
            handshake,
            store,
            proxy_client,
            sse_keepalive_seconds=sse_keepalive_seconds,
        )
        app.state.ws_proxy = WsProxy(cfg, handshake, store)
    else:
        app.state.handshake = None
        app.state.http_proxy = None
        app.state.ws_proxy = None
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
    app.include_router(portal_routes.router)
    app.include_router(proxy_routes.router)
    return app
