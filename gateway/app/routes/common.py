"""Helpers shared by the route modules.

Each route module used to carry its own copy of the three below, and the
copies drifted (the body limit was 8192 in one file and 4096 in the other).
Import them from here rather than writing another copy.

Decoupling is unchanged: ``require_admin`` goes through ``resolve_identity``
and ``read_json_object`` reads the request body only — neither touches
``docker`` nor the ``User`` table.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.audit import AuditStore
from app.auth.base import UserAdminProvider, UserIdentity
from app.llm_proxy import LlmProxyService
from app.presets.schemas import ContainerLaunchSpec
from app.routes.auth import resolve_identity

NO_STORE = {"cache-control": "no-store"}
# Bodies parsed by hand get no FastAPI validation, so the limit is set here. An
# account or a quota policy is a few hundred bytes; preset edits may carry skills.
MAX_JSON_BODY = 8192
MAX_PRESET_JSON_BODY = 512 * 1024


def llm_proxy_service(app: FastAPI) -> LlmProxyService | None:
    return getattr(app.state, "llm_proxy", None)


def audit_store(app: FastAPI) -> AuditStore | None:
    """Return the gateway's audit store if wired."""
    return getattr(app.state, "audit", None)


def user_admin_provider(app: FastAPI) -> UserAdminProvider | None:
    """The auth provider when it can manage accounts. SSO-style providers cannot."""
    auth = getattr(app.state, "auth", None)
    return auth if isinstance(auth, UserAdminProvider) else None


def iso_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def render_user_spec(
    app: FastAPI, injector: Any, role: str, user_id: str
) -> ContainerLaunchSpec:
    """Render a per-user launch spec off the event loop, keeping test fake compatibility."""
    # A restart may hold a rendered snapshot before Docker has registered its mount.
    # Track the request task through ensure_running without serializing launches.
    gates = getattr(app.state, "release_gates", None)
    if gates is not None:
        async with gates.setdefault(role, asyncio.Lock()):
            task = asyncio.current_task()
            if task is not None:
                roles = app.state.launch_roles
                roles[task] = role
                task.add_done_callback(lambda done: roles.pop(done, None))
    companion = getattr(app.state, "companion", None)
    companion_mcps = (
        await companion.container_mcp_specs(user_id) if companion is not None else ()
    )
    render_for_user = getattr(injector, "render_for_user", None)
    if callable(render_for_user):
        if companion_mcps:
            return await asyncio.to_thread(
                render_for_user, role, user_id, companion_mcps=companion_mcps
            )
        return await asyncio.to_thread(render_for_user, role, user_id)
    return await asyncio.to_thread(injector.render, role)


def json_error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status_code, headers=NO_STORE)


async def require_admin(request: Request) -> UserIdentity | Response:
    """The calling admin, or the 401 / 403 response to return in their place."""
    identity = await resolve_identity(request)
    if identity is None:
        return json_error(401, "unauthenticated")
    if not identity.is_admin:
        return json_error(403, "forbidden")
    return identity


async def read_json_object(
    request: Request, *, max_bytes: int = MAX_JSON_BODY
) -> dict[str, Any] | Response:
    """Parse a JSON object by hand without echoing rejected bodies.

    FastAPI's own 422 echoes the submitted body back, password included; this
    path never does.
    """
    raw = await request.body()
    if len(raw) > max_bytes:
        return json_error(400, "invalid request")
    try:
        payload = json.loads(raw)
    except ValueError:
        return json_error(400, "invalid request")
    if not isinstance(payload, dict):
        return json_error(400, "invalid request")
    return payload
