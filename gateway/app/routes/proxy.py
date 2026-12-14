"""HTTP, SSE, and WebSocket proxy routes under ``/u/{user}/``.

Enforces strict user ownership (even admins cannot browse another user's
``/u/<user>/`` prefix), ``308`` trailing-slash normalization without touching
``plugins/??...`` raw query bytes, and transparent container launch on demand.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.audit import record_audit
from app.presets.manager import PresetLoadError
from app.proxy.http_proxy import HttpProxy, filter_query_bytes
from app.proxy.ws_proxy import WsProxy
from app.routes.auth import resolve_identity
from app.routes.portal import (
    ensure_user_endpoint,
    map_launch_error,
    render_error,
    wants_html,
)
from app.runtime.base import BackendError, is_user_id, user_prefix

router = APIRouter(tags=["proxy"])
logger = logging.getLogger(__name__)

_HTTP_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
_NO_STORE = {"cache-control": "no-store"}


def _error_or_json(request: Request, status_code: int, title: str, detail: str) -> Response:
    if wants_html(request):
        return render_error(request.app.state.settings, status_code, title, detail)
    return JSONResponse({"detail": detail}, status_code=status_code, headers=_NO_STORE)


def _is_passive_sse_reconnect(request: Request) -> bool:
    """True for browser ``EventSource`` reconnects (``GET`` with ``Accept: text/event-stream``)."""
    if request.method.upper() != "GET":
        return False
    accept = request.headers.get("accept", "")
    media_types = {
        part.split(";", 1)[0].strip().lower()
        for part in accept.split(",")
        if part.split(";", 1)[0].strip()
    }
    return media_types == {"text/event-stream"}


@router.api_route("/u/{user}", methods=_HTTP_METHODS)
async def proxy_prefix_redirect(user: str, request: Request) -> Response:
    max_len = request.app.state.settings.max_user_len
    if not is_user_id(user, max_len=max_len):
        return _error_or_json(request, 404, "未找到", "无效的工作空间路径。")

    identity = await resolve_identity(request)
    if identity is None:
        if wants_html(request):
            return RedirectResponse(url="/login", status_code=303, headers=_NO_STORE)
        return JSONResponse({"detail": "unauthenticated"}, status_code=401, headers=_NO_STORE)

    if identity.user_id != user:
        return _error_or_json(request, 403, "无权访问", "无权访问其他用户的工作空间。")

    qs = filter_query_bytes(request.scope.get("query_string") or b"")
    location = user_prefix(user) + (f"?{qs.decode('latin-1')}" if qs else "")
    return Response(status_code=308, headers={"location": location, **_NO_STORE})


@router.api_route("/u/{user}/{path:path}", methods=_HTTP_METHODS)
async def proxy_http(user: str, path: str, request: Request) -> Response:
    max_len = request.app.state.settings.max_user_len
    if not is_user_id(user, max_len=max_len):
        return _error_or_json(request, 404, "未找到", "无效的工作空间路径。")

    identity = await resolve_identity(request)
    if identity is None:
        if wants_html(request):
            return RedirectResponse(url="/login", status_code=303, headers=_NO_STORE)
        return JSONResponse({"detail": "unauthenticated"}, status_code=401, headers=_NO_STORE)

    if identity.user_id != user:
        return _error_or_json(request, 403, "无权访问", "无权访问其他用户的工作空间。")

    http_proxy: HttpProxy | None = getattr(request.app.state, "http_proxy", None)
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None or http_proxy is None:
        return _error_or_json(
            request, 503, "服务暂不可用", "运行时后端未就绪，请稍后重试。"
        )

    if _is_passive_sse_reconnect(request):
        try:
            endpoint = await runtime.get_ready_endpoint(identity.user_id)
        except BackendError as exc:
            status_code, title, message = map_launch_error(exc)
            return _error_or_json(request, status_code, title, message)
        if endpoint is None:
            return JSONResponse(
                {"detail": "workspace is sleeping"},
                status_code=503,
                headers=_NO_STORE,
            )
    else:
        try:
            endpoint = await ensure_user_endpoint(request.app, identity)
        except (BackendError, PresetLoadError) as exc:
            status_code, title, message = map_launch_error(exc)
            return _error_or_json(request, status_code, title, message)

    if request.method.upper() == "POST" and path.lstrip("/") == "api/session/cancel":
        companion = getattr(request.app.state, "companion", None)
        if companion is not None:
            try:
                stopped = await companion.stop_active_tasks(
                    identity.user_id, reason="web_stop"
                )
                if stopped:
                    await record_audit(
                        getattr(request.app.state, "audit", None),
                        actor=identity.user_id,
                        action="companion.web_stop",
                        target=identity.user_id,
                    )
            except Exception:  # noqa: BLE001 — never block DSH cancel on companion failure
                logger.warning("companion web_stop failed user=%s", identity.user_id)

    return await http_proxy.forward(request, identity.user_id, path, endpoint)


@router.websocket("/u/{user}/{path:path}")
async def proxy_websocket(user: str, path: str, websocket: WebSocket) -> None:
    max_len = websocket.app.state.settings.max_user_len
    if not is_user_id(user, max_len=max_len):
        await websocket.send_denial_response(
            JSONResponse({"detail": "not found"}, status_code=404)
        )
        return

    identity = await resolve_identity(websocket)
    if identity is None:
        await websocket.send_denial_response(
            JSONResponse({"detail": "unauthenticated"}, status_code=401)
        )
        return

    if identity.user_id != user:
        await websocket.send_denial_response(
            JSONResponse({"detail": "forbidden"}, status_code=403)
        )
        return

    ws_proxy: WsProxy | None = getattr(websocket.app.state, "ws_proxy", None)
    runtime = getattr(websocket.app.state, "runtime", None)
    if runtime is None or ws_proxy is None:
        await websocket.send_denial_response(
            JSONResponse({"detail": "runtime unavailable"}, status_code=503)
        )
        return

    try:
        endpoint = await runtime.get_ready_endpoint(identity.user_id)
    except BackendError as exc:
        status_code, _title, message = map_launch_error(exc)
        await websocket.send_denial_response(
            JSONResponse({"detail": message}, status_code=status_code)
        )
        return
    if endpoint is None:
        await websocket.send_denial_response(
            JSONResponse({"detail": "workspace is sleeping"}, status_code=503)
        )
        return

    await ws_proxy.forward(websocket, identity.user_id, path, endpoint)
