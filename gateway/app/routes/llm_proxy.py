"""Internal LLM metering proxy endpoint and user/admin quota & usage APIs.

Strictly decoupled: delegates to ``app.state.llm_proxy``, ``app.state.runtime``,
``app.state.audit``, and ``resolve_identity``. Never imports ``docker`` and
never accesses database models directly.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from app.audit import record_audit
from app.auth.llm_tokens import VALID_SOURCE_TYPES
from app.config import LLM_INTERNAL_PATH
from app.llm_proxy import (
    VALID_QUOTA_SCOPES,
    VALID_SORT_FIELDS,
    LlmProxyService,
)
from app.routes.auth import resolve_identity
from app.routes.common import NO_STORE, json_error, read_json_object, require_admin
from app.runtime.base import RuntimeBackend

router = APIRouter(tags=["llm-proxy"])

_SCOPE_KEY_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")


def _llm_proxy(request: Request) -> LlmProxyService | None:
    return getattr(request.app.state, "llm_proxy", None)


def _parse_iso_datetime(raw: str | None) -> datetime | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@router.api_route(f"{LLM_INTERNAL_PATH}/{{subpath:path}}", methods=["GET", "POST"])
async def internal_llm_proxy(request: Request, subpath: str) -> Response:
    proxy = _llm_proxy(request)
    if proxy is None:
        return JSONResponse(
            {
                "error": {
                    "message": "llm metering proxy unavailable",
                    "type": "service_unavailable",
                    "param": None,
                    "code": "llm_proxy_unavailable",
                }
            },
            status_code=503,
            headers=NO_STORE,
        )
    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    return await proxy.forward(request, subpath, runtime)


@router.get("/api/me/llm/quota")
async def my_llm_quota(request: Request) -> JSONResponse:
    identity = await resolve_identity(request)
    if identity is None:
        return json_error(401, "unauthenticated")
    proxy = _llm_proxy(request)
    if proxy is None or proxy.store is None:
        return json_error(503, "llm metering unavailable")
    status = await proxy.get_user_quota_status(identity.user_id, identity.role)
    return JSONResponse(status, headers=NO_STORE)


@router.get("/api/admin/quotas")
async def list_quotas(request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    proxy = _llm_proxy(request)
    if proxy is None or proxy.store is None:
        return json_error(503, "llm metering unavailable")
    policies = await proxy.store.list_quotas()
    return JSONResponse(
        {
            "quotas": [
                {
                    "scope_type": item.scope_type,
                    "scope_key": item.scope_key,
                    "daily_limit_tokens": item.daily_limit_tokens,
                    "monthly_limit_tokens": item.monthly_limit_tokens,
                    "updated_by": item.updated_by,
                    "updated_at": item.updated_at.isoformat(),
                }
                for item in policies
            ]
        },
        headers=NO_STORE,
    )


@router.put("/api/admin/quotas/{scope_type}/{scope_key}")
async def upsert_quota(scope_type: str, scope_key: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    proxy = _llm_proxy(request)
    if proxy is None or proxy.store is None:
        return json_error(503, "llm metering unavailable")
    if scope_type not in VALID_QUOTA_SCOPES or not _SCOPE_KEY_RE.fullmatch(scope_key):
        return json_error(400, "invalid quota scope")

    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload

    allowed_fields = {"daily_limit_tokens", "monthly_limit_tokens"}
    unknown = set(payload) - allowed_fields
    if unknown:
        return json_error(400, f"unknown field: {sorted(unknown)[0]}")
    if not payload:
        return json_error(400, "no quota fields provided")
    # The store replaces the whole policy. A missing limit would silently
    # become "unlimited", so a caller must state both; ``null`` means unlimited.
    missing = sorted(allowed_fields - set(payload))
    if missing:
        return json_error(400, f"missing field: {missing[0]}; send both limits, null for unlimited")

    daily_raw = payload.get("daily_limit_tokens")
    monthly_raw = payload.get("monthly_limit_tokens")
    for name, val in (("daily_limit_tokens", daily_raw), ("monthly_limit_tokens", monthly_raw)):
        if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 0):
            return json_error(400, f"invalid {name}")

    policy = await proxy.store.upsert_quota(
        scope_type,
        scope_key,
        daily_limit_tokens=daily_raw,
        monthly_limit_tokens=monthly_raw,
        updated_by=admin.user_id,
    )
    await record_audit(
        getattr(request.app.state, "audit", None),
        actor=admin.user_id,
        action="admin.quota_update",
        target=f"{policy.scope_type}:{policy.scope_key}",
        detail=f"daily={policy.daily_limit_tokens} monthly={policy.monthly_limit_tokens}",
    )
    return JSONResponse(
        {
            "quota": {
                "scope_type": policy.scope_type,
                "scope_key": policy.scope_key,
                "daily_limit_tokens": policy.daily_limit_tokens,
                "monthly_limit_tokens": policy.monthly_limit_tokens,
                "updated_by": policy.updated_by,
                "updated_at": policy.updated_at.isoformat(),
            }
        },
        headers=NO_STORE,
    )


@router.delete("/api/admin/quotas/{scope_type}/{scope_key}")
async def delete_quota(scope_type: str, scope_key: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    proxy = _llm_proxy(request)
    if proxy is None or proxy.store is None:
        return json_error(503, "llm metering unavailable")
    if scope_type not in VALID_QUOTA_SCOPES or not _SCOPE_KEY_RE.fullmatch(scope_key):
        return json_error(400, "invalid quota scope")

    deleted = await proxy.store.delete_quota(scope_type, scope_key)
    if deleted:
        await record_audit(
            getattr(request.app.state, "audit", None),
            actor=admin.user_id,
            action="admin.quota_delete",
            target=f"{scope_type}:{scope_key}",
        )
    return JSONResponse({"deleted": deleted}, headers=NO_STORE)


@router.get("/api/admin/llm/usage")
async def admin_llm_usage(
    request: Request,
    user_id: str | None = Query(default=None),
    role: str | None = Query(default=None),
    model: str | None = Query(default=None),
    source_type: str | None = Query(default=None),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    sort_by: str = Query(default="created_at"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    proxy = _llm_proxy(request)
    if proxy is None or proxy.store is None:
        return json_error(503, "llm metering unavailable")
    if source_type is not None and source_type not in VALID_SOURCE_TYPES:
        return json_error(400, "invalid source_type")
    if sort_by not in VALID_SORT_FIELDS:
        return json_error(400, "invalid sort_by")

    try:
        start_dt = _parse_iso_datetime(start)
        end_dt = _parse_iso_datetime(end)
    except ValueError:
        return json_error(400, "invalid start or end timestamp")

    result = await proxy.store.query_usage(
        user_id=user_id,
        role=role,
        model=model,
        source_type=source_type,
        start=start_dt,
        end=end_dt,
        sort_by=sort_by,
        limit=limit,
        offset=offset,
    )
    # The console's "today" and "this month" count usage from these instants,
    # in the zone the quota itself counts in — not in the browser's zone.
    day_start, month_start = proxy.store.quota_window_starts()
    return JSONResponse(
        {
            "metering_enabled": proxy.metering_enabled,
            "active_streams": proxy.active_streams,
            "quota_windows": {
                "day_start": day_start.isoformat(),
                "month_start": month_start.isoformat(),
                "utc_offset_hours": request.app.state.settings.llm_quota_utc_offset_hours,
            },
            "summary": {
                "request_count": result.summary.request_count,
                "prompt_tokens": result.summary.prompt_tokens,
                "completion_tokens": result.summary.completion_tokens,
                "cached_tokens": result.summary.cached_tokens,
                "total_tokens": result.summary.total_tokens,
                "unmetered_count": result.summary.unmetered_count,
            },
            "by_role": [
                {
                    "role": bucket.key,
                    "request_count": bucket.request_count,
                    "prompt_tokens": bucket.prompt_tokens,
                    "completion_tokens": bucket.completion_tokens,
                    "cached_tokens": bucket.cached_tokens,
                    "total_tokens": bucket.total_tokens,
                }
                for bucket in result.by_role
            ],
            "by_model": [
                {
                    "model": bucket.key,
                    "request_count": bucket.request_count,
                    "prompt_tokens": bucket.prompt_tokens,
                    "completion_tokens": bucket.completion_tokens,
                    "cached_tokens": bucket.cached_tokens,
                    "total_tokens": bucket.total_tokens,
                }
                for bucket in result.by_model
            ],
            "by_user": [
                {
                    "user_id": bucket.key,
                    "request_count": bucket.request_count,
                    "prompt_tokens": bucket.prompt_tokens,
                    "completion_tokens": bucket.completion_tokens,
                    "cached_tokens": bucket.cached_tokens,
                    "total_tokens": bucket.total_tokens,
                }
                for bucket in result.by_user
            ],
            "items": [
                {
                    "id": item.id,
                    "user_id": item.user_id,
                    "role": item.role,
                    "source_type": item.source_type,
                    "model": item.model,
                    "prompt_tokens": item.prompt_tokens,
                    "completion_tokens": item.completion_tokens,
                    "cached_tokens": item.cached_tokens,
                    "total_tokens": item.total_tokens,
                    "latency_ms": item.latency_ms,
                    "status_code": item.status_code,
                    "created_at": item.created_at.isoformat(),
                }
                for item in result.items
            ],
            "limit": limit,
            "offset": offset,
        },
        headers=NO_STORE,
    )
