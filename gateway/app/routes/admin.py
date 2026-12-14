"""The admin console page, account management and its read-only feeds.

- ``/admin`` is the console; ``/admin/containers``, where the operations view
  used to live, redirects there. The page reads ``/api/admin/overview`` and
  ``/api/admin/audit``: every container and its activity, the reaper's counters
  and the audit stream. Read-only — nothing here starts, stops or removes a
  container at an admin's request.
- ``/api/admin/users`` and ``/api/admin/roles`` manage local accounts. Every
  change is audited. An account may carry a profile (name, department, phone):
  a self-registered one must, since its login name is an ID number, and the
  console shows the name where it used to show the login name.

Decoupling: accounts go through ``UserAdminProvider`` (an ``AuthProvider``
extension), containers through ``RuntimeBackend`` and ``ActivityTracker``.
This module never imports ``docker`` and never touches the ``User`` table.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app.auth.base import UserInfo, IdentityNumberTakenError
from app.audit import AUDIT_ACTION_MAX, AUDIT_PAGE_MAX, AUDIT_TARGET_MAX, record_audit
from app.presets.manager import PresetManager
from app.presets.schemas import RolePreset
from app.routes.auth import resolve_identity
from app.routes.common import (
    NO_STORE,
    audit_store,
    iso_or_none,
    json_error,
    read_json_object,
    require_admin,
    user_admin_provider,
)
from app.routes.pages import render
from app.routes.portal import render_error
from app.runtime.activity import ActivityTracker, verdict_name
from app.runtime.base import BackendError, RuntimeBackend, is_user_id
from app.runtime.duration import RunDurationStore, UserDurationStats
from app.runtime.safe_sleep import SafeSleepOutcome, safe_sleep_container
from app.runtime.volumes import read_host_disk

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin"])

# The states the ops view counts as "asleep": exactly the ones the reaper may remove.
_SHELL_STATES = frozenset({"exited", "created", "dead"})
# Fields ``PATCH /api/admin/users/{user_id}`` accepts, each with the JSON type it must have.
_PATCH_FIELDS: dict[str, type] = {
    "role": str,
    "is_admin": bool,
    "is_disabled": bool,
    "password": str,
    "full_name": str,
    "department": str,
    "phone": str,
}
# The three an administrator may also give an account when creating it.
_PROFILE_FIELDS = ("full_name", "department", "phone")


def _user_payload(info: UserInfo) -> dict[str, object]:
    return {
        "user_id": info.user_id,
        "id_number_masked": info.id_number_masked,
        "role": info.role,
        "is_admin": info.is_admin,
        "is_disabled": info.is_disabled,
        "created_at": iso_or_none(info.created_at),
        "last_login_at": iso_or_none(info.last_login_at),
        "full_name": info.full_name,
        "department": info.department,
        "phone": info.phone,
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


# --- the console page and its read-only feeds -----------------------------------


@router.get("/admin", include_in_schema=False)
async def admin_console(request: Request) -> Response:
    identity = await resolve_identity(request)
    if identity is None:
        return RedirectResponse(url="/login", status_code=303, headers=NO_STORE)
    settings: Settings = request.app.state.settings
    if not identity.is_admin:
        return render_error(settings, 403, "无权访问", "仅管理员可查看管理后台。")
    return HTMLResponse(
        render(settings, "admin.html", username=identity.display_name), headers=NO_STORE
    )


@router.get("/admin/containers", include_in_schema=False)
async def admin_containers_moved() -> Response:
    """The operations view used to live here; a saved bookmark still lands on the console."""
    return RedirectResponse(url="/admin", status_code=303, headers=NO_STORE)


@router.get("/admin/", include_in_schema=False)
async def admin_console_trailing_slash() -> Response:
    """``/admin/`` is the console too, without a second copy of the page at two addresses."""
    return RedirectResponse(url="/admin", status_code=303, headers=NO_STORE)


def companion_online(state: Any, user_id: str) -> bool | None:
    """Whether the user's local companion is connected; ``None`` when no companion service is wired."""
    bridge = getattr(getattr(state, "companion", None), "bridge", None)
    return bridge.is_online(user_id) if bridge is not None else None


@router.get("/api/admin/overview")
async def overview(request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    state = request.app.state
    runtime: RuntimeBackend | None = getattr(state, "runtime", None)
    tracker: ActivityTracker | None = getattr(state, "activity", None)
    if runtime is None or tracker is None:
        return json_error(503, "runtime unavailable")
    try:
        containers = await runtime.list_managed()
    except BackendError:
        return json_error(503, "runtime unavailable")

    duration_store: RunDurationStore | None = getattr(state, "duration", None)
    durations: dict[str, UserDurationStats] = {}
    if duration_store is not None:
        try:
            durations = await duration_store.summary_all(
                now=tracker.now(), window_days=state.settings.container_runs_retention_days
            )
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
                "created_at": iso_or_none(container.created_at),
                "finished_at": iso_or_none(container.finished_at),
                "last_active": iso_or_none(last_active),
                "idle_seconds": int(idle.total_seconds()) if idle is not None else None,
                "in_flight": tracker.in_flight(container.user_id),
                "active_requests": tracker.active_requests(container.user_id),
                "open_streams": tracker.open_streams(container.user_id),
                "current_run_started_at": (
                    iso_or_none(stats.current_run_started_at) if stats is not None else None
                ),
                "current_run_seconds": (
                    stats.current_run_seconds if stats is not None else None
                ),
                "total_run_seconds": stats.total_run_seconds if stats is not None else 0,
                "companion_online": companion_online(state, container.user_id),
                "last_probe": (
                    {"at": iso_or_none(note.at), "verdict": verdict_name(note.verdict)}
                    if note is not None
                    else None
                ),
            }
        )

    reaper = getattr(state, "reaper", None)
    disk = await asyncio.to_thread(
        read_host_disk,
        state.settings.data_dir,
        warn_pct=state.settings.disk_warn_used_percent,
        crit_pct=state.settings.disk_crit_used_percent,
    )
    return JSONResponse(
        {
            "generated_at": tracker.now().isoformat(),
            "capacity": state.settings.max_running_containers,
            "container_runs_retention_days": state.settings.container_runs_retention_days,
            "lru_evictions_total": int(getattr(runtime, "lru_evictions_total", 0)),
            "totals": {
                "running": running,
                "stopped": stopped,
                "other": len(containers) - running - stopped,
            },
            "disk_alert": {
                "level": disk.level,
                "used_percent": disk.used_percent,
                "free_bytes": disk.free_bytes,
                "total_bytes": disk.total_bytes,
                "warn_percent": disk.warn_percent,
                "crit_percent": disk.crit_percent,
            },
            "containers": items,
            # Policy and counters of the loop; ``None`` when no reaper is wired.
            "reaper": reaper.status() if reaper is not None else None,
        },
        headers=NO_STORE,
    )


@router.get("/api/admin/audit")
async def audit_stream(
    request: Request,
    limit: int = Query(50, ge=1, le=AUDIT_PAGE_MAX),
    offset: int = Query(0, ge=0),
    action: str | None = Query(default=None, min_length=1, max_length=AUDIT_ACTION_MAX),
    target: str | None = Query(default=None, min_length=1, max_length=AUDIT_TARGET_MAX),
) -> Response:
    """Newest first, narrowed to one exact ``action`` and/or one exact ``target`` when given."""
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    return await _audit_page(request.app, limit=limit, offset=offset, action=action, target=target)


@router.post("/api/admin/audit")
async def search_audit(request: Request) -> Response:
    """Read the audit trail without putting a login name in the request URL."""
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload
    limit = payload.get("limit", 50)
    offset = payload.get("offset", 0)
    action = payload.get("action")
    target = payload.get("target")
    if type(limit) is not int or not 1 <= limit <= AUDIT_PAGE_MAX:
        return json_error(400, "invalid request")
    if type(offset) is not int or offset < 0:
        return json_error(400, "invalid request")
    for value, max_length in ((action, AUDIT_ACTION_MAX), (target, AUDIT_TARGET_MAX)):
        if value is not None and (not isinstance(value, str) or not 1 <= len(value) <= max_length):
            return json_error(400, "invalid request")
    return await _audit_page(request.app, limit=limit, offset=offset, action=action, target=target)


async def _audit_page(
    app: FastAPI, *, limit: int, offset: int, action: str | None, target: str | None
) -> Response:
    audit = audit_store(app)
    if audit is None:
        return json_error(503, "audit unavailable")
    entries = await audit.recent(limit=limit, offset=offset, action=action, target=target)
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
            "action": action,
            "target": target,
        },
        headers=NO_STORE,
    )


@router.get("/api/admin/audit/actions")
async def audit_actions(request: Request) -> Response:
    """Every action name currently in the trail, for the console's filter."""
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    audit = audit_store(request.app)
    if audit is None:
        return json_error(503, "audit unavailable")
    return JSONResponse({"actions": await audit.actions()}, headers=NO_STORE)


# --- accounts and roles --------------------------------------------------------

_NO_LOCAL_ACCOUNTS = "account management needs the local auth provider"


@router.get("/api/admin/users")
async def list_users(request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    admin_api = user_admin_provider(request.app)
    if admin_api is None:
        return json_error(404, _NO_LOCAL_ACCOUNTS)
    users = await admin_api.list_users()
    return JSONResponse({"users": [_user_payload(user) for user in users]}, headers=NO_STORE)


@router.post("/api/admin/users", status_code=201)
async def create_user(request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    admin_api = user_admin_provider(request.app)
    if admin_api is None:
        return json_error(404, _NO_LOCAL_ACCOUNTS)
    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload

    id_number = payload.get("id_number")
    password = payload.get("password")
    role = payload.get("role")
    is_admin = payload.get("is_admin", False)
    if not all(isinstance(value, str) for value in (id_number, password, role)):
        return json_error(400, "invalid request")
    if not isinstance(is_admin, bool):
        return json_error(400, "invalid request")
    if "password_confirm" in payload and payload["password_confirm"] != password:
        return json_error(400, "两次输入的密码不一致。")
    profile = {name: payload.get(name) for name in _PROFILE_FIELDS}
    if not all(isinstance(value, str) for value in profile.values()):
        return json_error(400, "invalid request")
    if role not in {preset.name for preset in await _assignable_roles(request.app)}:
        return json_error(422, "unknown role")

    try:
        identity = await admin_api.create_user(
            id_number=id_number, password=password, role=role, is_admin=is_admin, **profile
        )
    except IdentityNumberTakenError:
        return json_error(409, "该身份证号已注册。")
    except ValueError as exc:
        return json_error(400, str(exc))
    await record_audit(
        audit_store(request.app),
        actor=admin.user_id,
        action="admin.user_create",
        target=identity.user_id,
        detail=f"role={identity.role} is_admin={str(identity.is_admin).lower()}",
    )
    # Read the row back: it carries the profile as stored (trimmed) and its own timestamps.
    created = next(user for user in await admin_api.list_users() if user.user_id == identity.user_id)
    return JSONResponse({"user": _user_payload(created)}, status_code=201, headers=NO_STORE)


@router.patch("/api/admin/users/{user_id}")
async def update_user(user_id: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    admin_api = user_admin_provider(request.app)
    if admin_api is None:
        return json_error(404, _NO_LOCAL_ACCOUNTS)
    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload

    changes: dict[str, Any] = {}
    for name, value in payload.items():
        expected = _PATCH_FIELDS.get(name)
        if expected is None:
            return json_error(400, f"unknown field: {name}")
        if not isinstance(value, expected):
            return json_error(400, f"invalid field: {name}")
        changes[name] = value
    if not changes:
        return json_error(400, "no changes")
    if not is_user_id(user_id, max_len=request.app.state.settings.max_user_len):
        return json_error(404, "unknown user")
    # Nobody can lock themselves — and with them the platform — out.
    if user_id == admin.user_id and (
        changes.get("is_admin") is False or changes.get("is_disabled") is True
    ):
        return json_error(400, "an admin cannot drop their own admin rights or disable themselves")
    if "role" in changes and changes["role"] not in {
        preset.name for preset in await _assignable_roles(request.app)
    }:
        return json_error(422, "unknown role")

    try:
        info = await admin_api.update_user(user_id, **changes)
    except ValueError:
        return json_error(400, "invalid request")
    if info is None:
        return json_error(404, "unknown user")
    # Field names only: a value here may be a password.
    await record_audit(
        audit_store(request.app),
        actor=admin.user_id,
        action="admin.user_update",
        target=info.user_id,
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
    return JSONResponse({"user": _user_payload(info), "container": container}, headers=NO_STORE)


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
        result = await safe_sleep_container(
            runtime,
            tracker,
            user_id,
            reason="role_changed",
            actor=actor,
            audit=audit_store(app),
            duration=getattr(app.state, "duration", None),
            handshake=getattr(app.state, "handshake", None),
        )
    except BackendError as exc:
        logger.warning("role change could not sleep container user=%s: %s", user_id, exc)
        return "kept"
    if result.outcome is SafeSleepOutcome.STOPPED:
        return "stopped"
    if result.outcome is SafeSleepOutcome.NOT_RUNNING:
        return "none"
    return "kept"


@router.get("/api/admin/roles")
async def list_roles(request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    presets = await _assignable_roles(request.app)
    admin_api = user_admin_provider(request.app)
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
        headers=NO_STORE,
    )
