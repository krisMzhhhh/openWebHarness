"""Helpers shared by the route modules.

Each route module used to carry its own copy of the three below, and the
copies drifted (the body limit was 8192 in one file and 4096 in the other).
Import them from here rather than writing another copy.

Decoupling is unchanged: ``require_admin`` goes through ``resolve_identity``
and ``read_json_object`` reads the request body only — neither touches
``docker`` nor the ``User`` table.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.audit import AuditStore
from app.auth.base import UserIdentity
from app.llm_proxy import LlmProxyService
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
