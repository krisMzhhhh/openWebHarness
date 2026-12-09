"""Portal landing page, container launch/status/restart APIs, and error views.

Strictly decoupled: talks only to ``AuthProvider`` (via ``resolve_identity``),
``PresetInjector``, ``RuntimeBackend``, ``StateStore`` and ``AuditStore``.
"""

from __future__ import annotations

import asyncio
import html
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app.auth.base import UserIdentity
from app.audit import record_audit
from app.llm_proxy import LLM_TOKEN_ENV
from app.presets.manager import PresetLoadError
from app.presets.schemas import ContainerLaunchSpec
from app.routes.auth import resolve_identity
from app.runtime.base import (
    BackendError,
    CapacityError,
    ContainerExitedError,
    DockerUnavailableError,
    Endpoint,
    LaunchTimeoutError,
    RuntimeBackend,
    StateStore,
    container_name,
    user_prefix,
)
from app.runtime.docker_probe import retrieve_exception
from app.runtime.duration import safe_record_start, safe_record_stop

router = APIRouter(tags=["portal"])

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_LAUNCHING_TEMPLATE = (_TEMPLATES_DIR / "launching.html").read_text(encoding="utf-8")
_ERROR_TEMPLATE = (_TEMPLATES_DIR / "error.html").read_text(encoding="utf-8")
_UNAUTHENTICATED = {"detail": "unauthenticated"}
_NO_STORE = {"cache-control": "no-store"}


def render_launching(username: str, target_url: str) -> HTMLResponse:
    body = _LAUNCHING_TEMPLATE.replace(
        "<!--username-->", html.escape(username, quote=True)
    ).replace("<!--target_url-->", html.escape(target_url, quote=True))
    return HTMLResponse(body, headers=_NO_STORE)


def render_error(status_code: int, title: str, message: str) -> HTMLResponse:
    body = (
        _ERROR_TEMPLATE.replace("<!--status-->", html.escape(str(status_code), quote=True))
        .replace("<!--title-->", html.escape(title, quote=True))
        .replace("<!--message-->", html.escape(message, quote=True))
    )
    return HTMLResponse(body, status_code=status_code, headers=_NO_STORE)


def wants_html(request: Request) -> bool:
    return (
        request.method.upper() in {"GET", "HEAD"}
        and "text/html" in request.headers.get("accept", "").lower()
    )


def map_launch_error(exc: Exception) -> tuple[int, str, str]:
    if isinstance(exc, CapacityError):
        return (503, "工作空间已满", "当前在线工作空间已达上限，请稍后再试。")
    if isinstance(exc, LaunchTimeoutError):
        return (504, "启动超时", "工作空间启动超时，请稍后重试。")
    if isinstance(exc, ContainerExitedError):
        return (502, "启动异常", "工作空间容器异常退出，请联系管理员。")
    return (503, "服务暂不可用", "工作空间暂时无法启动，请稍后重试。")


async def _render_spec(
    app: FastAPI, injector: Any, role: str, user_id: str
) -> ContainerLaunchSpec:
    """Render a per-user launch spec off the event loop, keeping test fake compatibility."""
    companion = getattr(app.state, "companion", None)
    companion_mcps = (
        await companion.container_mcp_specs(user_id) if companion is not None else ()
    )
    llm_proxy = getattr(app.state, "llm_proxy", None)
    llm_kwargs: dict[str, str] = {}
    if llm_proxy is not None and llm_proxy.enabled and llm_proxy.internal_base_url:
        llm_kwargs = {
            "llm_base_url_override": llm_proxy.internal_base_url,
            "llm_api_key_env_override": LLM_TOKEN_ENV,
        }
    render_for_user = getattr(injector, "render_for_user", None)
    if callable(render_for_user):
        if companion_mcps or llm_kwargs:
            kwargs: dict[str, Any] = dict(llm_kwargs)
            if companion_mcps:
                kwargs["companion_mcps"] = companion_mcps
            return await asyncio.to_thread(render_for_user, role, user_id, **kwargs)
        return await asyncio.to_thread(render_for_user, role, user_id)
    return await asyncio.to_thread(injector.render, role)


async def ensure_user_endpoint(app: FastAPI, identity: UserIdentity) -> Endpoint:
    runtime: RuntimeBackend | None = getattr(app.state, "runtime", None)
    if runtime is None:
        raise DockerUnavailableError("runtime unavailable")
    endpoint = await runtime.get_ready_endpoint(identity.user_id)
    if endpoint is not None:
        return endpoint
    injector = getattr(app.state, "preset_injector", None)
    if injector is None:
        raise PresetLoadError("preset injector unavailable")

    launches: dict[str, asyncio.Task[Endpoint]] | None = getattr(
        app.state, "user_launches", None
    )
    if launches is None:
        launches = {}
        app.state.user_launches = launches

    pending = launches.get(identity.user_id)
    if pending is None or pending.done():
        store: StateStore | None = getattr(app.state, "state_store", None)

        async def _render_and_launch() -> Endpoint:
            try:
                if store is not None:
                    # A launch runs before its request holds an in-flight slot.
                    # Stamp the arrival inside the single-flight task so no
                    # await sits between checking ``launches`` and storing it.
                    await store.touch(identity.user_id)
                spec = await _render_spec(app, injector, identity.role, identity.user_id)
                endpoint = await runtime.ensure_running(
                    identity.user_id, role=identity.role, spec=spec
                )
                await safe_record_start(
                    getattr(app.state, "duration", None),
                    identity.user_id,
                    container_name=container_name(identity.user_id),
                    role=identity.role,
                )
                # One row per launch, not per request waiting on it.
                await record_audit(
                    getattr(app.state, "audit", None),
                    actor=identity.user_id,
                    action="container.launch",
                    target=identity.user_id,
                )
                return endpoint
            finally:
                if launches.get(identity.user_id) is asyncio.current_task():
                    del launches[identity.user_id]

        pending = asyncio.create_task(_render_and_launch())
        launches[identity.user_id] = pending
        pending.add_done_callback(retrieve_exception)

    return await asyncio.shield(pending)


@router.get("/")
async def portal_home(request: Request) -> Response:
    identity = await resolve_identity(request)
    if identity is None:
        return RedirectResponse(url="/login", status_code=303, headers=_NO_STORE)
    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    if runtime is None:
        return render_error(503, "服务暂不可用", "运行时后端未就绪，请稍后重试。")
    try:
        endpoint = await runtime.get_ready_endpoint(identity.user_id)
    except BackendError as exc:
        status_code, title, message = map_launch_error(exc)
        return render_error(status_code, title, message)
    target_url = user_prefix(identity.user_id)
    if endpoint is not None:
        return RedirectResponse(url=target_url, status_code=303, headers=_NO_STORE)
    return render_launching(identity.username, target_url)


@router.get("/api/me/container/status")
async def container_status(request: Request) -> JSONResponse:
    identity = await resolve_identity(request)
    if identity is None:
        return JSONResponse(_UNAUTHENTICATED, status_code=401, headers=_NO_STORE)
    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    if runtime is None:
        return JSONResponse(
            {"detail": "runtime unavailable"}, status_code=503, headers=_NO_STORE
        )
    try:
        ready = await runtime.get_ready_endpoint(identity.user_id) is not None
        status = "running" if ready else "stopped"
        if not ready and await runtime.get_endpoint(identity.user_id) is not None:
            status = "starting"
    except BackendError as exc:
        status_code, _title, message = map_launch_error(exc)
        return JSONResponse({"detail": message}, status_code=status_code, headers=_NO_STORE)
    state_store: StateStore = request.app.state.state_store
    return JSONResponse(
        {
            "status": status,
            "ready": ready,
            "url": user_prefix(identity.user_id),
            "in_flight": state_store.in_flight(identity.user_id),
        },
        headers=_NO_STORE,
    )


@router.post("/api/me/container/launch")
async def container_launch(request: Request) -> JSONResponse:
    identity = await resolve_identity(request)
    if identity is None:
        return JSONResponse(_UNAUTHENTICATED, status_code=401, headers=_NO_STORE)
    try:
        await ensure_user_endpoint(request.app, identity)
    except (BackendError, PresetLoadError) as exc:
        status_code, _title, message = map_launch_error(exc)
        return JSONResponse({"detail": message}, status_code=status_code, headers=_NO_STORE)
    state_store: StateStore = request.app.state.state_store
    await state_store.touch(identity.user_id)
    return JSONResponse(
        {
            "status": "running",
            "ready": True,
            "url": user_prefix(identity.user_id),
        },
        headers=_NO_STORE,
    )


@router.post("/api/me/container/restart")
async def container_restart(request: Request) -> JSONResponse:
    identity = await resolve_identity(request)
    if identity is None:
        return JSONResponse(_UNAUTHENTICATED, status_code=401, headers=_NO_STORE)
    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    if runtime is None:
        return JSONResponse(
            {"detail": "runtime unavailable"}, status_code=503, headers=_NO_STORE
        )
    handshake = getattr(request.app.state, "handshake", None)
    injector = getattr(request.app.state, "preset_injector", None)
    launches: dict[str, asyncio.Task[Endpoint]] | None = getattr(
        request.app.state, "user_launches", None
    )
    state_store: StateStore = request.app.state.state_store
    try:
        if launches is not None:
            pending = launches.get(identity.user_id)
            if pending is not None and not pending.done():
                try:
                    await asyncio.shield(pending)
                except Exception:  # noqa: BLE001 — stop proceeds based on current runtime state
                    pass
        # The restart is user activity, and it holds no in-flight slot while
        # it stops the container. Stamp the clock first, or the reaper may
        # mistake the about-to-restart container for an idle one.
        await state_store.touch(identity.user_id)
        await runtime.stop(identity.user_id)
        duration = getattr(request.app.state, "duration", None)
        await safe_record_stop(duration, identity.user_id, reason="user_restart")
        if handshake is not None:
            handshake.invalidate(identity.user_id)
        if injector is None:
            raise PresetLoadError("preset injector unavailable")
        spec = await _render_spec(request.app, injector, identity.role, identity.user_id)
        await runtime.ensure_running(identity.user_id, role=identity.role, spec=spec)
        await safe_record_start(
            duration,
            identity.user_id,
            container_name=container_name(identity.user_id),
            role=identity.role,
        )
    except (BackendError, PresetLoadError) as exc:
        status_code, _title, message = map_launch_error(exc)
        return JSONResponse({"detail": message}, status_code=status_code, headers=_NO_STORE)
    await state_store.touch(identity.user_id)
    await record_audit(
        getattr(request.app.state, "audit", None),
        actor=identity.user_id,
        action="container.restart",
        target=identity.user_id,
    )
    return JSONResponse(
        {
            "status": "running",
            "ready": True,
            "url": user_prefix(identity.user_id),
        },
        headers=_NO_STORE,
    )
