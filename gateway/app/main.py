"""FastAPI entry — settings, SQLite, health probes, and the auth / runtime slots.

User containers join ``DOCKER_NETWORK`` and publish no host port (ADR-006), so
full-stack local development runs the containerised gateway with source mount::

    docker compose -f deploy/docker-compose.dev.yml -f deploy/docker-compose.source.yml --env-file deploy/.env up -d

Running ``uvicorn`` directly on the host is only for containerless portal / API
debugging (``--timeout-graceful-shutdown`` avoids Windows Proactor hangs)::

    uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8080 --timeout-graceful-shutdown 5
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.staticfiles import StaticFiles

from app.auth.base import AuthProvider
from app.auth.local_db import LocalDBAuth
from app.auth.session import SameOriginMiddleware, SessionStore
from app.audit import AuditStore
from app.companion import CompanionBridge, CompanionService, CompanionStore, resolve_gateway_secret
from app.config import Settings, get_settings
from app.db.database import Database, create_database, init_db
from app.llm_proxy import LlmProxyService, LlmUsageStore
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.presets.store import PresetStore
from app.proxy.handshake import HandshakeManager
from app.redaction import redact_secrets
from app.proxy.http_proxy import SSE_KEEPALIVE_SECONDS, HttpProxy, effective_proto
from app.proxy.ws_proxy import WsProxy
from app.routes import admin as admin_routes
from app.routes import admin_ops as admin_ops_routes
from app.routes import admin_presets as admin_presets_routes
from app.routes import auth as auth_routes
from app.routes import companion as companion_routes
from app.routes import health
from app.routes import llm_proxy as llm_proxy_routes
from app.routes import portal as portal_routes
from app.routes import proxy as proxy_routes
from app.runtime.activity import ActivityTracker, SessionProbe
from app.runtime.base import Endpoint, InMemoryStateStore, RuntimeBackend, StateStore
from app.runtime.docker_backend import DockerBackend
from app.runtime.docker_probe import DockerProbe
from app.runtime.duration import RunDurationStore
from app.runtime.reaper import Reaper
from app.runtime.volumes import VolumeScanner, VolumeUsageStore

logger = logging.getLogger(__name__)

# Stylesheets and scripts served at ``/static``: code only, nothing anyone uploads.
_STATIC_DIR = Path(__file__).resolve().parent / "static"


class _RevalidatedStaticFiles(StaticFiles):
    """Static files the browser revalidates on every load.

    A gateway update replaces these files. Left to heuristic caching a browser
    could keep running yesterday's script against today's API.
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache"
        return response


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
    audit: AuditStore | None = None,
    session_probe: SessionProbe | None = None,
    activity: ActivityTracker | None = None,
    reaper: Reaper | None = None,
    duration: RunDurationStore | None = None,
    companion: CompanionService | None = None,
    llm_proxy: LlmProxyService | None = None,
    llm_http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Application factory.

    Tests inject a temp database, a fake Docker ping, or a fake ``AuthProvider``.
    When ``auth`` is omitted, lifespan builds ``LocalDBAuth`` and bootstraps
    the admin account if both bootstrap settings are present.

    A ``runtime`` backend brings its own ``/readyz`` probe; an explicit
    ``docker_ping`` still wins, and with neither a standalone probe is used.

    Layer 7 is assembled the same way: ``SessionProbe`` (sharing the proxy's
    handshake cookies), ``ActivityTracker``, ``AuditStore`` and ``Reaper``,
    all on ``app.state`` before the lifespan runs. Only the loop's start waits
    for the lifespan, and only when ``REAPER_ENABLED`` is on.
    """

    cfg = settings or get_settings()
    owns_database = database is None
    injected_auth = auth
    gateway_secret = resolve_gateway_secret(cfg)
    store = state_store or InMemoryStateStore()
    presets_dir = cfg.presets_dir if cfg.presets_dir is not None else (cfg.data_dir / "presets")
    preset_manager = getattr(preset_injector, "manager", None) or PresetManager(presets_dir)
    injector = preset_injector or PresetInjector(
        preset_manager,
        cfg.data_dir / "rendered",
        llm_base_url=cfg.llm_internal_base_url,
    )
    default_probe: DockerProbe | None = None
    if runtime is None:
        default_probe = DockerProbe(
            call_timeout=cfg.readyz_timeout_seconds, base_url=cfg.docker_host
        )
        resolved_runtime: RuntimeBackend = DockerBackend(
            cfg, probe=default_probe, gateway_secret=gateway_secret
        )
    else:
        resolved_runtime = runtime

    owns_proxy_client = proxy_http_client is None
    proxy_client = proxy_http_client or httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
        # Strictly below DSH's measured 5s keep-alive so idle pooled sockets close locally first.
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50, keepalive_expiry=3.0),
    )
    user_launches: dict[str, asyncio.Task[Endpoint]] = {}
    handshake = HandshakeManager(resolved_runtime, proxy_client)
    # The reaper's probe shares the proxy's cookie cache. A background probe
    # has no browser scheme to forward, so it presents the configured public
    # one, exactly as the proxy does on behalf of a browser.
    owns_probe = session_probe is None
    probe = session_probe or SessionProbe(
        handshake,
        proto=effective_proto(cfg, {}),
        timeout=cfg.session_probe_timeout_seconds,
    )
    tracker = activity if activity is not None else ActivityTracker(store, probe)
    # With a database handed in the audit trail exists at once. Otherwise the
    # lifespan opens one and attaches it to the reaper it finds without.
    resolved_audit = audit if audit is not None else (
        AuditStore(database) if database is not None else None
    )
    resolved_duration = duration if duration is not None else (
        RunDurationStore(database, clock=tracker.now) if database is not None else None
    )
    resolved_companion = companion if companion is not None else CompanionService(
        cfg,
        CompanionStore(database) if database is not None else None,
        CompanionBridge(),
        gateway_secret,
    )
    owns_companion = companion is None
    owns_llm_client = llm_http_client is None
    llm_client = llm_http_client or httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(
            connect=10.0,
            read=cfg.llm_upstream_timeout_seconds,
            write=30.0,
            pool=10.0,
        ),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50, keepalive_expiry=30.0),
    )
    resolved_llm_proxy = llm_proxy if llm_proxy is not None else LlmProxyService(
        cfg,
        (
            LlmUsageStore(
                database,
                clock=tracker.now,
                utc_offset_hours=cfg.llm_quota_utc_offset_hours,
            )
            if database is not None
            else None
        ),
        preset_manager,
        gateway_secret,
        llm_client,
        state_store=store,
    )
    owns_llm_proxy = llm_proxy is None
    owns_reaper = reaper is None
    resolved_reaper = reaper if reaper is not None else Reaper(
        resolved_runtime, tracker, cfg, audit=resolved_audit, duration=resolved_duration
    )
    resolved_volume_store = VolumeUsageStore(database, clock=tracker.now) if database is not None else None

    def _resolve_probe_image() -> str | None:
        for candidate in (cfg.registration_default_role, "default"):
            try:
                return preset_manager.load(candidate).preset.image
            except Exception:  # noqa: BLE001
                continue
        for role_name in preset_manager.list_roles():
            try:
                return preset_manager.load(role_name).preset.image
            except Exception:  # noqa: BLE001
                continue
        return None

    resolved_volume_scanner = VolumeScanner(
        resolved_runtime,
        resolved_volume_store,
        cfg,
        image_resolver=_resolve_probe_image,
        clock=tracker.now,
    )
    if isinstance(resolved_runtime, DockerBackend):
        resolved_runtime.attach_evictor(
            tracker, audit=resolved_audit, duration=resolved_duration
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = database or create_database(cfg.database_url)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        if cfg.presets_dir is not None:
            cfg.presets_dir.mkdir(parents=True, exist_ok=True)

        await db.migrate()
        init_db(db)
        app.state.database = db
        if resolved_audit is None:
            app.state.audit = AuditStore(db)
            if owns_reaper:
                resolved_reaper.attach_audit(app.state.audit)
            if isinstance(resolved_runtime, DockerBackend):
                resolved_runtime.attach_audit(app.state.audit)
        if resolved_duration is None:
            app.state.duration = RunDurationStore(db, clock=tracker.now)
            if owns_reaper:
                resolved_reaper.attach_duration(app.state.duration)
            if isinstance(resolved_runtime, DockerBackend):
                resolved_runtime.attach_duration(app.state.duration)
        if resolved_volume_store is None:
            app.state.volume_store = VolumeUsageStore(db, clock=tracker.now)
            resolved_volume_scanner.attach_store(app.state.volume_store)
        if owns_companion and database is None:
            resolved_companion.attach_store(CompanionStore(db))
        if owns_llm_proxy and database is None:
            resolved_llm_proxy.attach_store(
                LlmUsageStore(
                    db,
                    clock=tracker.now,
                    utc_offset_hours=cfg.llm_quota_utc_offset_hours,
                )
            )
        if injected_auth is None:
            local = LocalDBAuth(db, cfg)
            await local.warmup()
            roles = (
                await asyncio.to_thread(preset_manager.list_roles)
                if cfg.bootstrap_admin_id_number and cfg.bootstrap_admin_password else []
            )
            await local.bootstrap_admin(role="admin" if "admin" in roles else "default")
            app.state.auth = local
        else:
            app.state.auth = injected_auth
        logger.info(
            "gateway ready data_dir=%s max_body_mb=%s cookie_secure=%s "
            "docker_network=%s internal_gateway_url=%s llm_metering=%s",
            cfg.data_dir,
            cfg.max_body_mb,
            cfg.cookie_secure,
            cfg.docker_network,
            cfg.internal_gateway_url,
            cfg.llm_metering_enabled,
        )
        if cfg.reaper_enabled:
            resolved_reaper.start()
        if cfg.volume_scan_enabled:
            resolved_volume_scanner.start()
        try:
            yield
        finally:
            # Flush completed LLM usage events first while the database is still open.
            await resolved_llm_proxy.aclose()
            if owns_llm_client:
                await llm_client.aclose()
            # First, so background loops cannot begin a stop while the runtime closes.
            await resolved_volume_scanner.aclose()
            await resolved_reaper.aclose()
            for task in list(user_launches.values()):
                task.cancel()
            if user_launches:
                await asyncio.gather(*user_launches.values(), return_exceptions=True)
            if owns_proxy_client:
                await proxy_client.aclose()
            await resolved_runtime.aclose()
            if owns_probe:
                await probe.aclose()
            await resolved_companion.aclose()
            if owns_database:
                await db.dispose()

    app = FastAPI(
        title=f"{cfg.brand_name} Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.sessions = sessions or SessionStore(timedelta(days=cfg.session_ttl_days))
    app.state.auth = injected_auth
    app.state.runtime = resolved_runtime
    app.state.state_store = store
    app.state.preset_injector = injector
    llm_base_url = getattr(injector, "llm_base_url", None) or cfg.llm_internal_base_url
    app.state.preset_store = PresetStore(preset_manager, llm_base_url=llm_base_url)
    app.state.user_launches = user_launches
    app.state.release_gates = WeakValueDictionary()
    app.state.launch_roles = {}
    app.state.handshake = handshake
    app.state.session_probe = probe
    app.state.activity = tracker
    app.state.audit = resolved_audit
    app.state.duration = resolved_duration
    app.state.volume_store = resolved_volume_store
    app.state.volume_scanner = resolved_volume_scanner
    app.state.reaper = resolved_reaper
    app.state.companion = resolved_companion
    app.state.llm_proxy = resolved_llm_proxy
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
            return portal_routes.render_error(cfg, 500, "服务内部错误", "请求处理失败，请稍后重试。")
        return JSONResponse(
            {"detail": "internal server error"},
            status_code=500,
            headers={"cache-control": "no-store"},
        )

    app.add_middleware(SameOriginMiddleware)
    app.include_router(health.router)
    app.include_router(auth_routes.router)
    app.include_router(companion_routes.router)
    app.include_router(llm_proxy_routes.router)
    app.include_router(portal_routes.router)
    app.include_router(proxy_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(admin_ops_routes.router)
    app.include_router(admin_presets_routes.router)
    app.mount("/static", _RevalidatedStaticFiles(directory=_STATIC_DIR), name="static")
    return app
