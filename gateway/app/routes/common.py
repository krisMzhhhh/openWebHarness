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

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from app.auth.base import UserIdentity
from app.routes.auth import resolve_identity

NO_STORE = {"cache-control": "no-store"}
# Bodies parsed by hand get no FastAPI validation, so the limit is set here. An
# account or a quota policy is a few hundred bytes.
MAX_JSON_BODY = 8192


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


async def read_json_object(request: Request) -> dict[str, Any] | Response:
    """Parse a small JSON object by hand.

    FastAPI's own 422 echoes the submitted body back, password included; this
    path never does.
    """
    raw = await request.body()
    if len(raw) > MAX_JSON_BODY:
        return json_error(400, "invalid request")
    try:
        payload = json.loads(raw)
    except ValueError:
        return json_error(400, "invalid request")
    if not isinstance(payload, dict):
        return json_error(400, "invalid request")
    return payload
