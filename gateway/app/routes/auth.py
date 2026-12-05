"""Login, logout, and the session probe.

These routes talk only to ``AuthProvider`` and ``SessionStore``. They do not
import ``User`` or ``docker``. Cross-site writes and WebSocket upgrades are
rejected by ``SameOriginMiddleware`` before this module runs.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.requests import HTTPConnection

from app.auth.base import UserIdentity
from app.auth.session import attach_session_cookie, clear_session_cookie
from app.config import Settings

router = APIRouter(tags=["auth"])

_TEMPLATE = (Path(__file__).resolve().parents[1] / "templates" / "login.html").read_text(
    encoding="utf-8"
)
_ERROR_HTML = '<p class="error">用户名或密码不正确</p>'
_INVALID = {"detail": "invalid credentials"}
_UNAUTHENTICATED = {"detail": "unauthenticated"}
_NO_STORE = {"cache-control": "no-store"}


def _page(*, failed: bool) -> str:
    # The error snippet is a constant. The submitted username is never interpolated.
    return _TEMPLATE.replace("<!--error-->", _ERROR_HTML if failed else "")


def _wants_json(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    return "application/json" in content_type.lower()


def _unauthorized(*, as_json: bool) -> Response:
    if as_json:
        return JSONResponse(_INVALID, status_code=401, headers=_NO_STORE)
    return HTMLResponse(_page(failed=True), status_code=401, headers=_NO_STORE)


def _identity_payload(identity: UserIdentity) -> dict[str, object]:
    return {
        "user_id": identity.user_id,
        "username": identity.username,
        "role": identity.role,
        "is_admin": identity.is_admin,
    }


async def _read_credentials(request: Request) -> tuple[str, str] | Response:
    raw = await request.body()
    if len(raw) > 8192:
        return JSONResponse({"detail": "invalid request"}, status_code=400)
    if _wants_json(request):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return JSONResponse({"detail": "invalid request"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"detail": "invalid request"}, status_code=400)
        username = payload.get("username", "")
        password = payload.get("password", "")
        if not isinstance(username, str) or not isinstance(password, str):
            return _unauthorized(as_json=True)
        return username, password
    form = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
    username = form.get("username", [""])[0]
    password = form.get("password", [""])[0]
    return username, password


@router.get("/login", response_class=HTMLResponse)
async def login_page() -> HTMLResponse:
    return HTMLResponse(_page(failed=False), headers=_NO_STORE)


@router.post("/login")
async def login(request: Request) -> Response:
    parsed = await _read_credentials(request)
    if isinstance(parsed, Response):
        return parsed
    username, password = parsed
    as_json = _wants_json(request)
    if len(username) > 64 or len(password) > 1024:
        return _unauthorized(as_json=as_json)
    identity = await request.app.state.auth.authenticate(username, password)
    if identity is None:
        return _unauthorized(as_json=as_json)
    settings: Settings = request.app.state.settings
    # A new login replaces any session the browser still holds.
    request.app.state.sessions.revoke(request.cookies.get(settings.effective_cookie_name))
    token = request.app.state.sessions.issue(identity.user_id)
    if as_json:
        response: Response = JSONResponse(_identity_payload(identity), headers=_NO_STORE)
    else:
        response = RedirectResponse(url="/", status_code=303, headers=_NO_STORE)
    attach_session_cookie(response, settings, token)
    return response


@router.post("/logout", status_code=204)
async def logout(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    token = request.cookies.get(settings.effective_cookie_name)
    request.app.state.sessions.revoke(token)
    response = Response(status_code=204, headers=_NO_STORE)
    clear_session_cookie(response, settings)
    return response


async def resolve_identity(connection: HTTPConnection) -> UserIdentity | None:
    """Resolve the current authenticated principal from the session cookie."""
    settings: Settings = connection.app.state.settings
    token = connection.cookies.get(settings.effective_cookie_name)
    user_id = connection.app.state.sessions.get_user_id(token)
    if user_id is None:
        return None
    identity = await connection.app.state.auth.get_identity(user_id)
    if identity is None:
        connection.app.state.sessions.revoke(token)
    return identity


@router.get("/api/me")
async def me(request: Request) -> JSONResponse:
    identity = await resolve_identity(request)
    if identity is None:
        return JSONResponse(_UNAUTHENTICATED, status_code=401, headers=_NO_STORE)
    return JSONResponse(_identity_payload(identity), headers=_NO_STORE)
