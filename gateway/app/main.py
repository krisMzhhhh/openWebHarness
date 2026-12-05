"""FastAPI entry — settings, SQLite, health probes, and the auth / runtime slots.

Run locally (from ``gateway/``)::

    uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8080
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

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
from app.runtime.base import Endpoint, InMemoryStateStore, RuntimeBackend, StateStore
from app.runtime.docker_backend import DockerBackend
from app.runtime.docker_probe import DockerProbe

logger = logging.getLogger(__name__)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(token|password|secret|api_key)=([^\s&;,\"']+)"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(dsh-auth-[a-z0-9_-]*)=([^\s;,\"']+)"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)((?:__Host-)?openharness_session)=([^\s;,\"']+)"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._~+/=-]+)"), r"\1[REDACTED]"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{6,})\b"), "[REDACTED]"),
)


def redact_secrets(text: str) -> str:
    """Scrub tokens, session cookies, and API keys before emitting log lines."""
    masked = text
    for pattern, repl in _SECRET_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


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
    default_probe: DockerProbe | None = None
    if runtime is None:
        default_probe = DockerProbe(
            call_timeout=cfg.readyz_timeout_seconds, base_url=cfg.docker_host
        )
        resolved_runtime: RuntimeBackend = DockerBackend(cfg, probe=default_probe)
    else:
        resolved_runtime = runtime

    owns_proxy_client = proxy_http_client is None
    proxy_client = proxy_http_client or httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
    )
    user_launches: dict[str, asyncio.Task[Endpoint]] = {}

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
            for task in list(user_launches.values()):
                task.cancel()
            if user_launches:
                await asyncio.gather(*user_launches.values(), return_exceptions=True)
            if owns_proxy_client:
                await proxy_client.aclose()
            await resolved_runtime.aclose()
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
    app.state.runtime = resolved_runtime
    app.state.state_store = store
    app.state.preset_injector = injector
    app.state.user_launches = user_launches
    handshake = HandshakeManager(resolved_runtime, proxy_client)
    app.state.handshake = handshake
    app.state.http_proxy = HttpProxy(
        cfg,
        handshake,
        store,
        proxy_client,
        sse_keepalive_seconds=sse_keepalive_seconds,
    )
    app.state.ws_proxy = WsProxy(cfg, handshake, store)
    if docker_ping is not None:
        app.state.docker_ping = docker_ping
    elif runtime is not None:
        app.state.docker_ping = runtime.ping
    else:
        assert default_probe is not None
        app.state.docker_ping = default_probe

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> Response:
        logger.error(
            "unhandled request error method=%s path=%s exc=%s",
            request.method,
            redact_secrets(request.url.path),
            type(exc).__name__,
        )
        if portal_routes.wants_html(request):
            return portal_routes.render_error(500, "服务内部错误", "请求处理失败，请稍后重试。")
        return JSONResponse(
            {"detail": "internal server error"},
            status_code=500,
            headers={"cache-control": "no-store"},
        )

    app.add_middleware(SameOriginMiddleware)
    app.include_router(health.router)
    app.include_router(auth_routes.router)
    app.include_router(portal_routes.router)
    app.include_router(proxy_routes.router)
    return app
