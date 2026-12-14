"""Login, logout, self-service sign-up, and the session probe.

These routes talk only to ``AuthProvider`` and ``SessionStore``. They do not
import ``User`` or ``docker``. Cross-site writes and WebSocket upgrades are
rejected by ``SameOriginMiddleware`` before this module runs.

A page never reflects the login form: every error and notice on the login page is
a constant of this module. The sign-up page does put a refused form back into its
boxes (never the passwords), escaped on the way.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
from urllib.parse import parse_qs

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.requests import HTTPConnection

from app.auth.base import (
    SelfRegistrationProvider,
    UserIdentity,
    IdentityNumberTakenError,
)
from app.auth.session import attach_session_cookie, clear_session_cookie
from app.config import Settings
from app.routes.pages import accepts_html, render

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])

_ERROR_HTML = '<p class="error">身份证号或密码不正确</p>'
_INVALID = {"detail": "invalid credentials"}
_UNAUTHENTICATED = {"detail": "unauthenticated"}
_NO_STORE = {"cache-control": "no-store"}
_MAX_BODY_BYTES = 8192
_REGISTER_LINK = '<a class="btn" href="/register">注册</a>'
# What the login page says after a redirect from /register, by the ``registered`` query value.
_REGISTERED = {
    "1": "注册成功，请用身份证号登录。",
    "pending": "注册成功。管理员审核通过后才能登录。",
}
# Sign-up refusals, one constant each.
_REGISTER_CLOSED = "管理员暂未开放自助注册，请联系管理员开通账号。"
_REGISTER_PASSWORD_MISMATCH = "两次输入的密码不一致。"
_REGISTER_TAKEN = "该身份证号已注册，请直接登录；忘记密码请联系管理员。"
_REGISTER_UNAVAILABLE = "注册暂不可用，请稍后再试或联系管理员。"
_REGISTER_INVALID = "invalid request"
_SIGNUP_FIELDS = ("id_number", "full_name", "department", "phone", "password")
# What the sign-up page puts back after a refusal, so one wrong field does not cost
# the whole form. The passwords are never among them.
_ECHOED_FIELDS = ("full_name", "department", "phone")


def _page(request: Request, *, failed: bool, register: str = "", notice: str = "") -> str:
    # The snippets are constants. The submitted ID number is never interpolated.
    return render(
        request.app.state.settings,
        "login.html",
        raw={
            "login_action": "/login?companion=1" if request.query_params.get("companion") == "1" else "/login",
            "error": _ERROR_HTML if failed else "",
            "register": register,
            "notice": notice,
        },
    )


def _register_page(
    settings: Settings,
    error: str = "",
    *,
    closed: bool = False,
    typed: dict[str, str] | None = None,
) -> str:
    """The sign-up page.

    ``error`` is one of this module's constants. ``typed`` is the form as the visitor
    filled it: its non-credential fields go back into their boxes, escaped, so a
    refusal does not empty the form. A closed sign-up shows no form.
    """
    snippet = f'<p class="error">{html.escape(error)}</p>' if error else ""
    echoed = {name: (typed or {}).get(name, "") for name in _ECHOED_FIELDS}
    return render(
        settings,
        "register.html",
        raw={"error": snippet, "form-hidden": " hidden" if closed else ""},
        **echoed,
    )


def _wants_json(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    return "application/json" in content_type.lower()


def _unauthorized(request: Request, *, as_json: bool) -> Response:
    if as_json:
        return JSONResponse(_INVALID, status_code=401, headers=_NO_STORE)
    return HTMLResponse(_page(request, failed=True), status_code=401, headers=_NO_STORE)


async def _signup(request: Request) -> SelfRegistrationProvider | None:
    """Sign-up while it is open: the switch is on and the auth provider can create accounts."""
    settings: Settings = request.app.state.settings
    auth = getattr(request.app.state, "auth", None)
    if not settings.registration_enabled or not isinstance(auth, SelfRegistrationProvider):
        return None
    return auth if await auth.registration_ready() else None


async def _role_loads(app: FastAPI, role: str) -> bool:
    """Whether ``role`` names a preset that loads: an account with any other role could never launch."""
    manager = getattr(getattr(app.state, "preset_injector", None), "manager", None)
    if manager is None:
        return False
    try:
        await asyncio.to_thread(manager.load, role)
    except Exception:  # noqa: BLE001 — a broken preset must close sign-up, not crash the request
        return False
    return True


def _identity_payload(identity: UserIdentity) -> dict[str, object]:
    return {
        "user_id": identity.user_id,
        "id_number_masked": identity.id_number_masked,
        "role": identity.role,
        "is_admin": identity.is_admin,
    }


async def _read_payload(request: Request) -> tuple[dict[str, object] | None, bool]:
    """The posted fields (a JSON object or a form) and whether the request was JSON.

    ``None`` when the body is too large, is not valid JSON, or is JSON but not an object.
    """
    raw = await request.body()
    as_json = _wants_json(request)
    if len(raw) > _MAX_BODY_BYTES:
        return None, as_json
    if as_json:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return None, as_json
        return (payload, as_json) if isinstance(payload, dict) else (None, as_json)
    form = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
    return {name: values[0] for name, values in form.items()}, as_json


async def _read_credentials(request: Request) -> tuple[str, str] | Response:
    payload, as_json = await _read_payload(request)
    if payload is None:
        return JSONResponse({"detail": "invalid request"}, status_code=400)
    id_number = payload.get("id_number", "")
    password = payload.get("password", "")
    if not isinstance(id_number, str) or not isinstance(password, str):
        return _unauthorized(request, as_json=as_json)
    return id_number, password


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> HTMLResponse:
    registered = _REGISTERED.get(request.query_params.get("registered", ""))
    body = _page(
        request,
        failed=False,
        register=_REGISTER_LINK if (await _signup(request)) is not None else "",
        notice=f'<p class="notice">{registered}</p>' if registered else "",
    )
    return HTMLResponse(body, headers=_NO_STORE)


@router.post("/login")
async def login(request: Request) -> Response:
    parsed = await _read_credentials(request)
    if isinstance(parsed, Response):
        return parsed
    id_number, password = parsed
    as_json = _wants_json(request)
    if len(id_number) > 64 or len(password) > 1024:
        return _unauthorized(request, as_json=as_json)
    identity = await request.app.state.auth.authenticate(id_number, password)
    if identity is None:
        return _unauthorized(request, as_json=as_json)
    settings: Settings = request.app.state.settings
    # A new login replaces any session the browser still holds.
    request.app.state.sessions.revoke(request.cookies.get(settings.effective_cookie_name))
    token = request.app.state.sessions.issue(identity.user_id)
    if as_json:
        response: Response = JSONResponse(_identity_payload(identity), headers=_NO_STORE)
    else:
        target = "/companion" if request.query_params.get("companion") == "1" else "/"
        response = RedirectResponse(url=target, status_code=303, headers=_NO_STORE)
    attach_session_cookie(response, settings, token)
    return response


@router.post("/logout", status_code=204, responses={303: {"description": "Return to login"}})
async def logout(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    token = request.cookies.get(settings.effective_cookie_name)
    request.app.state.sessions.revoke(token)
    if accepts_html(request) and not _wants_json(request):
        response: Response = RedirectResponse("/login", status_code=303, headers=_NO_STORE)
    else:
        response = Response(status_code=204, headers=_NO_STORE)
    clear_session_cookie(response, settings)
    return response


# --- self-service sign-up ----------------------------------------------------------


def _signup_refused(
    request: Request,
    message: str,
    *,
    as_json: bool,
    status: int = 400,
    closed: bool = False,
    typed: dict[str, str] | None = None,
) -> Response:
    if as_json:
        return JSONResponse({"detail": message}, status_code=status, headers=_NO_STORE)
    return HTMLResponse(
        _register_page(request.app.state.settings, message, closed=closed, typed=typed),
        status_code=status,
        headers=_NO_STORE,
    )


@router.get("/register")
async def register_page(request: Request) -> Response:
    if await _signup(request) is None:
        return _signup_refused(request, _REGISTER_CLOSED, as_json=False, status=403, closed=True)
    return HTMLResponse(_register_page(request.app.state.settings), headers=_NO_STORE)


@router.post("/register")
async def register(request: Request) -> Response:
    signup = await _signup(request)
    if signup is None:
        return _signup_refused(
            request, _REGISTER_CLOSED, as_json=_wants_json(request), status=403, closed=True
        )
    payload, as_json = await _read_payload(request)
    # Every field has to be a string; nothing a visitor sent is coerced.
    values = [payload.get(name) for name in _SIGNUP_FIELDS] if payload is not None else []
    if len(values) != len(_SIGNUP_FIELDS) or not all(isinstance(value, str) for value in values):
        return _signup_refused(request, _REGISTER_INVALID, as_json=as_json)
    fields = dict(zip(_SIGNUP_FIELDS, values, strict=True))
    # The form asks for the password twice; a JSON caller sends it once.
    with_confirm = not as_json or "password_confirm" in payload
    if with_confirm and payload.get("password_confirm") != fields["password"]:
        return _signup_refused(
            request, _REGISTER_PASSWORD_MISMATCH, as_json=as_json, typed=fields
        )

    settings: Settings = request.app.state.settings
    role = settings.registration_default_role
    if not await _role_loads(request.app, role):
        logger.error("sign-up refused: REGISTRATION_DEFAULT_ROLE=%s names no loadable preset", role)
        return _signup_refused(
            request, _REGISTER_UNAVAILABLE, as_json=as_json, status=503, typed=fields
        )
    try:
        identity = await signup.register(
            id_number=fields["id_number"],
            password=fields["password"],
            full_name=fields["full_name"],
            department=fields["department"],
            phone=fields["phone"],
            role=role,
            is_disabled=settings.registration_requires_approval,
        )
    except IdentityNumberTakenError:
        return _signup_refused(
            request, _REGISTER_TAKEN, as_json=as_json, status=409, typed=fields
        )
    except ValueError as exc:
        return _signup_refused(request, str(exc), as_json=as_json, typed=fields)

    pending = settings.registration_requires_approval
    if as_json:
        return JSONResponse(
            {"user_id": identity.user_id, "pending": pending}, status_code=201, headers=_NO_STORE
        )
    return RedirectResponse(
        url="/login?registered=" + ("pending" if pending else "1"), status_code=303, headers=_NO_STORE
    )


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
