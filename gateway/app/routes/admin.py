"""Admin-only account management and the read-only operations view.

- ``/admin/containers`` with ``/api/admin/overview`` and ``/api/admin/audit``
  feeds the ops view: every container and its activity, the reaper's counters
  and the audit stream. Read-only — nothing here starts, stops or removes a
  container at an admin's request.
- ``/api/admin/users`` and ``/api/admin/roles`` manage local accounts. Every
  change is audited.

Decoupling: accounts go through ``UserAdminProvider`` (an ``AuthProvider``
extension), containers through ``RuntimeBackend`` and ``ActivityTracker``.
This module never imports ``docker`` and never touches the ``User`` table.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app.auth.base import UserAdminProvider, UserIdentity, UserInfo, UsernameTakenError
from app.audit import AUDIT_PAGE_MAX, AuditStore, record_audit
from app.presets.manager import PresetManager
from app.presets.schemas import RolePreset
from app.routes.auth import resolve_identity
from app.routes.portal import render_error
from app.runtime.activity import ActivityTracker, verdict_name
from app.runtime.base import BackendError, RuntimeBackend, is_user_id
from app.runtime.duration import RunDurationStore, UserDurationStats, safe_record_stop

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin"])

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_ADMIN_TEMPLATE = (_TEMPLATES_DIR / "admin_readonly.html").read_text(encoding="utf-8")
_NO_STORE = {"cache-control": "no-store"}
_MAX_BODY = 8192
# The states the ops view counts as "asleep": exactly the ones the reaper may remove.
_SHELL_STATES = frozenset({"exited", "created", "dead"})
# Fields ``PATCH /api/admin/users/{user_id}`` accepts, each with the JSON type it must have.
_PATCH_FIELDS: dict[str, type] = {
    "role": str,
    "is_admin": bool,
    "is_disabled": bool,
    "password": str,
}


def _json(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status_code, headers=_NO_STORE)


async def _require_admin(request: Request) -> UserIdentity | Response:
    """The calling admin, or the 401 / 403 response to return in their place."""
    identity = await resolve_identity(request)
    if identity is None:
        return _json(401, "unauthenticated")
    if not identity.is_admin:
        return _json(403, "forbidden")
    return identity


def _user_admin(app: FastAPI) -> UserAdminProvider | None:
    """The auth provider when it can manage accounts. SSO-style providers cannot."""
    auth = getattr(app.state, "auth", None)
    return auth if isinstance(auth, UserAdminProvider) else None


def _audit_store(app: FastAPI) -> AuditStore | None:
    return getattr(app.state, "audit", None)


async def _read_object(request: Request) -> dict[str, Any] | Response:
    """Parse a small JSON object by hand.

    FastAPI's own 422 echoes the submitted body back, password included; this
    path never does.
    """
    raw = await request.body()
    if len(raw) > _MAX_BODY:
        return _json(400, "invalid request")
    try:
        payload = json.loads(raw)
    except ValueError:
        return _json(400, "invalid request")
    if not isinstance(payload, dict):
        return _json(400, "invalid request")
    return payload


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _user_payload(info: UserInfo) -> dict[str, object]:
    return {
        "user_id": info.user_id,
        "username": info.username,
        "role": info.role,
        "is_admin": info.is_admin,
        "is_disabled": info.is_disabled,
        "created_at": _iso(info.created_at),
        "last_login_at": _iso(info.last_login_at),
    }


def _load_roles(manager: PresetManager) -> list[RolePreset]:
    """Every role whose preset loads. A broken preset cannot be assigned."""
    roles: list[RolePreset] = []
    for name in manager.list_roles():
        try:
            roles.append(manager.load(name).preset)
        except Exception as exc:  # noqa: BLE001 — one broken preset must not hide the others
            logger.warning("role %s cannot be assigned: %s", name, type(exc).__name__)
    return roles


async def _assignable_roles(app: FastAPI) -> list[RolePreset]:
    injector = getattr(app.state, "preset_injector", None)
    if injector is None:
        return []
    # Preset files live on disk; keep their reads off the event loop.
    return await asyncio.to_thread(_load_roles, injector.manager)


# --- operations view -----------------------------------------------------------


@router.get("/admin/containers")
async def admin_containers(request: Request) -> Response:
    identity = await resolve_identity(request)
    if identity is None:
        return RedirectResponse(url="/login", status_code=303, headers=_NO_STORE)
    if not identity.is_admin:
        return render_error(403, "无权访问", "仅管理员可查看运维视图。")
    body = _ADMIN_TEMPLATE.replace("<!--username-->", html.escape(identity.username, quote=True))
    return HTMLResponse(body, headers=_NO_STORE)


@router.get("/api/admin/overview")
async def overview(request: Request) -> Response:
    admin = await _require_admin(request)
    if isinstance(admin, Response):
        return admin
    state = request.app.state
    runtime: RuntimeBackend | None = getattr(state, "runtime", None)
    tracker: ActivityTracker | None = getattr(state, "activity", None)
    if runtime is None or tracker is None:
        return _json(503, "runtime unavailable")
    try:
        containers = await runtime.list_managed()
    except BackendError:
        return _json(503, "runtime unavailable")

    duration_store: RunDurationStore | None = getattr(state, "duration", None)
    durations: dict[str, UserDurationStats] = {}
    if duration_store is not None:
        try:
            durations = await duration_store.summary_all(now=tracker.now())
        except Exception as exc:  # noqa: BLE001 — overview remains available even if duration query fails
            logger.warning("overview could not read container durations: %s", type(exc).__name__)

    items: list[dict[str, object]] = []
    running = stopped = 0
    for container in sorted(containers, key=lambda item: item.user_id):
        last_active = await tracker.last_active(container.user_id)
        idle = None if last_active is None else tracker.now() - last_active
        note = tracker.last_probe(container.user_id)
        stats = durations.get(container.user_id)
        if container.running:
            running += 1
        elif container.state in _SHELL_STATES:
            stopped += 1
        items.append(
            {
                "user_id": container.user_id,
                "role": container.role,
                "state": container.state,
                "image": container.image,
                "container_id": container.container_id[:12],
                "preset_hash": container.preset_hash,
                "exit_code": container.exit_code,
                "created_at": _iso(container.created_at),
                "finished_at": _iso(container.finished_at),
                "last_active": _iso(last_active),
                "idle_seconds": int(idle.total_seconds()) if idle is not None else None,
                "in_flight": tracker.in_flight(container.user_id),
                "active_requests": tracker.active_requests(container.user_id),
                "open_streams": tracker.open_streams(container.user_id),
                "current_run_started_at": (
                    _iso(stats.current_run_started_at) if stats is not None else None
                ),
                "current_run_seconds": (
                    stats.current_run_seconds if stats is not None else None
                ),
                "total_run_seconds": stats.total_run_seconds if stats is not None else 0,
                "last_probe": (
                    {"at": _iso(note.at), "verdict": verdict_name(note.verdict)}
                    if note is not None
                    else None
                ),
            }
        )

    reaper = getattr(state, "reaper", None)
    return JSONResponse(
        {
            "generated_at": tracker.now().isoformat(),
            "capacity": state.settings.max_running_containers,
            "lru_evictions_total": int(getattr(runtime, "lru_evictions_total", 0)),
            "totals": {
                "running": running,
                "stopped": stopped,
                "other": len(containers) - running - stopped,
            },
            "containers": items,
            # Policy and counters of the loop; ``None`` when no reaper is wired.
            "reaper": reaper.status() if reaper is not None else None,
        },
        headers=_NO_STORE,
    )


@router.get("/api/admin/audit")
async def audit_stream(
    request: Request,
    limit: int = Query(50, ge=1, le=AUDIT_PAGE_MAX),
    offset: int = Query(0, ge=0),
) -> Response:
    admin = await _require_admin(request)
    if isinstance(admin, Response):
        return admin
    audit = _audit_store(request.app)
    if audit is None:
        return _json(503, "audit unavailable")
    entries = await audit.recent(limit=limit, offset=offset)
    return JSONResponse(
        {
            "items": [
                {
                    "id": entry.id,
                    "actor_user_id": entry.actor_user_id,
                    "action": entry.action,
                    "target": entry.target,
                    "detail": entry.detail,
                    "created_at": entry.created_at.isoformat(),
                }
                for entry in entries
            ],
            "limit": limit,
            "offset": offset,
        },
        headers=_NO_STORE,
    )


# --- accounts and roles --------------------------------------------------------

_NO_LOCAL_ACCOUNTS = "account management needs the local auth provider"


@router.get("/api/admin/users")
async def list_users(request: Request) -> Response:
    admin = await _require_admin(request)
    if isinstance(admin, Response):
        return admin
    admin_api = _user_admin(request.app)
    if admin_api is None:
        return _json(404, _NO_LOCAL_ACCOUNTS)
    users = await admin_api.list_users()
    return JSONResponse({"users": [_user_payload(user) for user in users]}, headers=_NO_STORE)


@router.post("/api/admin/users", status_code=201)
async def create_user(request: Request) -> Response:
    admin = await _require_admin(request)
    if isinstance(admin, Response):
        return admin
    admin_api = _user_admin(request.app)
    if admin_api is None:
        return _json(404, _NO_LOCAL_ACCOUNTS)
    payload = await _read_object(request)
    if isinstance(payload, Response):
        return payload

    username = payload.get("username")
    password = payload.get("password")
    role = payload.get("role")
    is_admin = payload.get("is_admin", False)
    if not all(isinstance(value, str) for value in (username, password, role)):
        return _json(400, "invalid request")
    if not isinstance(is_admin, bool):
        return _json(400, "invalid request")
    if role not in {preset.name for preset in await _assignable_roles(request.app)}:
        return _json(422, "unknown role")

    try:
        identity = await admin_api.create_user(
            username=username, password=password, role=role, is_admin=is_admin
        )
    except UsernameTakenError:
        return _json(409, "username already exists")
    except ValueError:
        return _json(400, "invalid request")
    await record_audit(
        _audit_store(request.app),
        actor=admin.user_id,
        action="admin.user_create",
        target=identity.username,
        detail=f"role={identity.role} is_admin={str(identity.is_admin).lower()}",
    )
    return JSONResponse(
        {
            "user": _user_payload(
                UserInfo(
                    user_id=identity.user_id,
                    username=identity.username,
                    role=identity.role,
                    is_admin=identity.is_admin,
                    is_disabled=False,
                    created_at=datetime.now(timezone.utc),
                )
            )
        },
        status_code=201,
        headers=_NO_STORE,
    )


@router.patch("/api/admin/users/{user_id}")
async def update_user(user_id: str, request: Request) -> Response:
    admin = await _require_admin(request)
    if isinstance(admin, Response):
        return admin
    admin_api = _user_admin(request.app)
    if admin_api is None:
        return _json(404, _NO_LOCAL_ACCOUNTS)
    payload = await _read_object(request)
    if isinstance(payload, Response):
        return payload

    changes: dict[str, Any] = {}
    for name, value in payload.items():
        expected = _PATCH_FIELDS.get(name)
        if expected is None:
            return _json(400, f"unknown field: {name}")
        if not isinstance(value, expected):
            return _json(400, f"invalid field: {name}")
        changes[name] = value
    if not changes:
        return _json(400, "no changes")
    if not is_user_id(user_id, max_len=request.app.state.settings.max_user_len):
        return _json(404, "unknown user")
    # Nobody can lock themselves — and with them the platform — out.
    if user_id == admin.user_id and (
        changes.get("is_admin") is False or changes.get("is_disabled") is True
    ):
        return _json(400, "an admin cannot drop their own admin rights or disable themselves")
    if "role" in changes and changes["role"] not in {
        preset.name for preset in await _assignable_roles(request.app)
    }:
        return _json(422, "unknown role")

    try:
        info = await admin_api.update_user(user_id, **changes)
    except ValueError:
        return _json(400, "invalid request")
    if info is None:
        return _json(404, "unknown user")
    # Field names only: a value here may be a password.
    await record_audit(
        _audit_store(request.app),
        actor=admin.user_id,
        action="admin.user_update",
        target=info.username,
        detail="fields=" + ",".join(sorted(changes)),
    )
    if "password" in changes or changes.get("is_disabled") is True:
        current_token = request.cookies.get(request.app.state.settings.effective_cookie_name)
        request.app.state.sessions.revoke_user(
            user_id,
            keep_token=current_token if user_id == admin.user_id else None,
        )
    container = (
        await _sleep_after_role_change(request.app, user_id, admin.user_id)
        if "role" in changes
        else "none"
    )
    return JSONResponse({"user": _user_payload(info), "container": container}, headers=_NO_STORE)


async def _sleep_after_role_change(app: FastAPI, user_id: str, actor: str) -> str:
    """Put a container to sleep after its user's role changed, when that is safe.

    The new preset is applied the next time the container starts. Rather than
    leave a more privileged container up for a user who never goes idle, the
    admin path applies the reaper's own rule at once: sleep only with no
    request in flight and ``session/list`` reporting nothing running.

    Returns ``"stopped"``, ``"kept"`` (busy or inconclusive) or ``"none"``
    (no ready container to begin with).
    """
    runtime: RuntimeBackend | None = getattr(app.state, "runtime", None)
    tracker: ActivityTracker | None = getattr(app.state, "activity", None)
    if runtime is None or tracker is None:
        return "none"
    try:
        endpoint = await runtime.get_ready_endpoint(user_id)
        if endpoint is None:
            return "none"
        if not (await tracker.confirm_idle(user_id, endpoint)).idle:
            return "kept"
        await runtime.stop(user_id)
    except BackendError as exc:
        logger.warning("role change could not sleep container user=%s: %s", user_id, exc)
        return "kept"
    await tracker.stopped(user_id)
    await safe_record_stop(
        getattr(app.state, "duration", None),
        user_id,
        reason="role_changed",
        stopped_at=tracker.now(),
    )
    await record_audit(
        _audit_store(app),
        actor=actor,
        action="container.stop",
        target=user_id,
        detail="reason=role_changed",
    )
    return "stopped"


@router.get("/api/admin/roles")
async def list_roles(request: Request) -> Response:
    admin = await _require_admin(request)
    if isinstance(admin, Response):
        return admin
    presets = await _assignable_roles(request.app)
    admin_api = _user_admin(request.app)
    counts: Counter[str] = Counter()
    if admin_api is not None:
        counts.update(user.role for user in await admin_api.list_users())
    return JSONResponse(
        {
            "roles": [
                {
                    "name": preset.name,
                    "display_name": preset.display_name,
                    "description": preset.description,
                    "users": counts[preset.name],
                }
                for preset in presets
            ]
        },
        headers=_NO_STORE,
    )
