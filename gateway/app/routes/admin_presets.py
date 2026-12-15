"""Admin routes for editing role presets, publishing snapshots, and rolling back.

All disk writes go through ``PresetStore`` inside ``asyncio.to_thread()``;
only image, llm.route and llm.api are locked to the host preset.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.audit import record_audit
from app.presets.manager import PresetLoadError
from app.presets.store import PresetDetail, PresetEditError, PresetStore, ReleaseConflict
from app.runtime.base import BackendError
from app.routes.common import (
    MAX_PRESET_JSON_BODY,
    NO_STORE,
    audit_store,
    json_error,
    llm_proxy_service,
    read_json_object,
    require_admin,
)

router = APIRouter(tags=["admin-presets"])

_PUBLISH_ALLOWED_FIELDS = frozenset(
    {
        "display_name",
        "description",
        "llm_display_name",
        "llm_base_url",
        "llm_api_key_env",
        "default_model",
        "models",
        "mcp_servers",
        "skills",
        "plugin_registry",
        "plugin_index_url",
        "note",
    }
)
_PUBLISH_REQUIRED_FIELDS = frozenset(
    {"display_name", "llm_display_name", "default_model", "models", "mcp_servers", "skills"}
)
_ROLLBACK_ALLOWED_FIELDS = frozenset({"version", "note"})
_PROBE_ALLOWED_FIELDS = frozenset({"base_url", "api_key_env"})


def _available_key_envs(app: FastAPI, current_env: str) -> list[dict[str, object]]:
    proxy = llm_proxy_service(app)
    return proxy.list_api_key_envs(extra_names=(current_env,)) if proxy is not None else []


def _preset_store_from_app(app: FastAPI) -> PresetStore | None:
    return getattr(app.state, "preset_store", None)


def _serialize_preset_detail(
    detail: PresetDetail, *, available_api_key_envs: list[dict[str, object]]
) -> dict[str, Any]:
    preset = detail.preset
    return {
        "name": preset.name,
        "display_name": preset.display_name,
        "description": preset.description,
        "default_model": preset.default_model,
        "llm_display_name": preset.llm.display_name,
        "llm_base_url": preset.llm.base_url,
        "llm_api_key_env": preset.llm.api_key_env,
        "plugin_registry": preset.plugin_registry,
        "plugin_index_url": preset.plugin_index_url,
        "available_api_key_envs": available_api_key_envs,
        "models": [model.model_dump(exclude_none=True) for model in preset.llm.models],
        "mcp_servers": [mcp.model_dump() for mcp in preset.mcp_servers],
        "skills": [asdict(skill) for skill in detail.skills],
        "active_version": detail.active_version,
        "skills_dir": preset.skills_dir,
        "readonly": {
            "image": preset.image,
            "llm_route": preset.llm.route,
            "llm_api": preset.llm.api,
        },
        "releases": [asdict(release) for release in detail.releases],
    }


def _preset_load_error_status(exc: PresetLoadError) -> int:
    message = str(exc)
    if "not found" in message or "invalid role name" in message or "escapes" in message:
        return 404
    return 400


@router.get("/api/admin/presets")
async def list_presets(request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    store = _preset_store_from_app(request.app)
    if store is None:
        return json_error(503, "preset store unavailable")
    items = await asyncio.to_thread(store.list_summaries)
    return JSONResponse({"presets": items}, headers=NO_STORE)


@router.get("/api/admin/presets/{role}")
async def get_preset_detail(role: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    store = _preset_store_from_app(request.app)
    if store is None:
        return json_error(503, "preset store unavailable")
    try:
        detail = await asyncio.to_thread(store.get_detail, role)
    except PresetLoadError as exc:
        return json_error(_preset_load_error_status(exc), str(exc))
    return JSONResponse(
        _serialize_preset_detail(
            detail,
            available_api_key_envs=_available_key_envs(request.app, detail.preset.llm.api_key_env),
        ),
        headers=NO_STORE,
    )


@router.put("/api/admin/presets/{role}")
async def publish_preset(role: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    store = _preset_store_from_app(request.app)
    if store is None:
        return json_error(503, "preset store unavailable")

    payload = await read_json_object(request, max_bytes=MAX_PRESET_JSON_BODY)
    if isinstance(payload, Response):
        return payload

    unknown = sorted(set(payload) - _PUBLISH_ALLOWED_FIELDS)
    if unknown:
        return json_error(400, f"unknown or read-only field: {unknown[0]}")
    missing = sorted(_PUBLISH_REQUIRED_FIELDS - set(payload))
    if missing:
        return json_error(400, f"missing field: {missing[0]}")

    display_name = payload["display_name"]
    description = payload.get("description", "")
    llm_display_name = payload["llm_display_name"]
    default_model = payload["default_model"]
    models = payload["models"]
    mcp_servers = payload["mcp_servers"]
    skills = payload["skills"]
    note = payload.get("note", "")
    llm_base_url = payload.get("llm_base_url")
    llm_api_key_env = payload.get("llm_api_key_env")
    has_plugin_registry = "plugin_registry" in payload
    has_plugin_index_url = "plugin_index_url" in payload
    plugin_registry = payload.get("plugin_registry")
    plugin_index_url = payload.get("plugin_index_url")

    if not all(
        isinstance(value, str)
        for value in (display_name, description, llm_display_name, default_model, note)
    ):
        return json_error(400, "invalid preset field type")
    for opt_str in (llm_base_url, llm_api_key_env, plugin_registry, plugin_index_url):
        if opt_str is not None and not isinstance(opt_str, str):
            return json_error(400, "invalid preset field type")
    if (
        not isinstance(models, list)
        or not all(isinstance(item, dict) for item in models)
        or not isinstance(mcp_servers, list)
        or not all(isinstance(item, dict) for item in mcp_servers)
        or not isinstance(skills, list)
        or not all(isinstance(item, dict) for item in skills)
    ):
        return json_error(400, "invalid preset list field")
    if len(note) > 200:
        return json_error(400, "note is too long")

    proxy = llm_proxy_service(request.app)
    if proxy is None:
        return json_error(503, "llm proxy unavailable")
    if llm_base_url is not None or llm_api_key_env is not None:
        try:
            current_detail = await asyncio.to_thread(store.get_detail, role)
        except PresetLoadError as exc:
            return json_error(_preset_load_error_status(exc), str(exc))
        try:
            proxy.validate_upstream_target(
                base_url=(
                    llm_base_url.strip()
                    if llm_base_url is not None
                    else current_detail.preset.llm.base_url
                ),
                api_key_env=(
                    llm_api_key_env.strip()
                    if llm_api_key_env is not None
                    else current_detail.preset.llm.api_key_env
                ),
            )
        except ValueError as exc:
            return json_error(400, str(exc))

    publish_kwargs: dict[str, Any] = {
        "display_name": display_name.strip(),
        "description": description,
        "llm_display_name": llm_display_name.strip(),
        "default_model": default_model.strip(),
        "models": models,
        "mcp_servers": mcp_servers,
        "skills": skills,
        "actor": admin.user_id,
        "note": note,
        "llm_base_url": llm_base_url,
        "llm_api_key_env": llm_api_key_env,
    }
    if has_plugin_registry:
        publish_kwargs["plugin_registry"] = plugin_registry
    if has_plugin_index_url:
        publish_kwargs["plugin_index_url"] = plugin_index_url

    try:
        published, detail = await asyncio.to_thread(store.publish, role, **publish_kwargs)
    except PresetLoadError as exc:
        return json_error(_preset_load_error_status(exc), str(exc))
    except (PresetEditError, ValueError) as exc:
        return json_error(400, str(exc))

    proxy.invalidate_preset_cache(role)

    await record_audit(
        audit_store(request.app),
        actor=admin.user_id,
        action="admin.preset_publish",
        target=role,
        detail=(
            f"version={published.version} models={published.model_count} "
            f"mcps={published.mcp_count} skills={published.skill_count}"
        ),
    )
    return JSONResponse(
        {
            "published": asdict(published),
            "preset": _serialize_preset_detail(
                detail,
                available_api_key_envs=_available_key_envs(
                    request.app, detail.preset.llm.api_key_env
                ),
            ),
        },
        headers=NO_STORE,
    )


@router.post("/api/admin/presets/{role}/probe-models")
async def probe_preset_models(role: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    store = _preset_store_from_app(request.app)
    proxy = llm_proxy_service(request.app)
    if store is None or proxy is None:
        return json_error(503, "llm proxy unavailable")
    try:
        await asyncio.to_thread(store.manager.load, role)
    except PresetLoadError as exc:
        return json_error(_preset_load_error_status(exc), str(exc))

    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload
    unknown = sorted(set(payload) - _PROBE_ALLOWED_FIELDS)
    if unknown:
        return json_error(400, f"unknown field: {unknown[0]}")
    base_url = payload.get("base_url")
    api_key_env = payload.get("api_key_env")
    if (
        not isinstance(base_url, str)
        or not base_url.strip()
        or not isinstance(api_key_env, str)
        or not api_key_env.strip()
    ):
        return json_error(400, "invalid request")

    try:
        result = await proxy.probe_upstream_models(
            base_url=base_url.strip(),
            api_key_env=api_key_env.strip(),
        )
    except ValueError as exc:
        return json_error(400, str(exc))
    return JSONResponse(result, headers=NO_STORE)


@router.delete("/api/admin/presets/{role}/releases/{version}")
async def delete_release(role: str, version: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    state = request.app.state
    store = _preset_store_from_app(request.app)
    if store is None or state.runtime is None:
        return json_error(503, "无法检查快照使用情况")

    async with state.release_gates.setdefault(role, asyncio.Lock()):
        if role in state.launch_roles.values():
            return json_error(409, "该角色有工作空间正在启动，请稍后重试")
        try:
            containers = await state.runtime.list_managed()
            if any(c.role == role and c.skills_release == version for c in containers):
                return json_error(409, "仍有容器挂载此快照，请先用当前版本重建相关容器")
            await asyncio.to_thread(store.delete_release, role, version=version)
        except ReleaseConflict as exc:
            return json_error(409, str(exc))
        except PresetLoadError as exc:
            return json_error(_preset_load_error_status(exc), str(exc))
        except ValueError as exc:
            return json_error(400, str(exc))
        except BackendError:
            return json_error(503, "无法核实容器挂载，未删除快照")
        except OSError:
            logging.getLogger(__name__).exception("release cleanup failed for %s/%s", role, version)
            return json_error(500, "快照清理失败，请刷新并检查服务器文件权限")

    await record_audit(
        audit_store(request.app), actor=admin.user_id, action="admin.preset_delete_release",
        target=role, detail=f"version={version}",
    )
    return Response(status_code=204, headers=NO_STORE)


@router.post("/api/admin/presets/{role}/rollback")
async def rollback_preset(role: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    store = _preset_store_from_app(request.app)
    if store is None:
        return json_error(503, "preset store unavailable")

    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload

    unknown = sorted(set(payload) - _ROLLBACK_ALLOWED_FIELDS)
    if unknown:
        return json_error(400, f"unknown field: {unknown[0]}")
    version = payload.get("version")
    note = payload.get("note", "")
    if not isinstance(version, str) or not version.strip() or not isinstance(note, str):
        return json_error(400, "invalid request")
    clean_version = version.strip()
    clean_note = note.strip()
    if len(clean_note) > 200:
        return json_error(400, "note is too long")

    try:
        detail = await asyncio.to_thread(store.rollback, role, version=clean_version)
    except PresetLoadError as exc:
        return json_error(_preset_load_error_status(exc), str(exc))
    except (PresetEditError, ValueError) as exc:
        return json_error(400, str(exc))

    proxy = llm_proxy_service(request.app)
    if proxy is not None:
        proxy.invalidate_preset_cache(role)

    audit_detail = f"version={clean_version}"
    if clean_note:
        audit_detail += f" note={clean_note}"
    await record_audit(
        audit_store(request.app),
        actor=admin.user_id,
        action="admin.preset_rollback",
        target=role,
        detail=audit_detail,
    )
    return JSONResponse(
        {
            "preset": _serialize_preset_detail(
                detail,
                available_api_key_envs=_available_key_envs(
                    request.app, detail.preset.llm.api_key_env
                ),
            )
        },
        headers=NO_STORE,
    )
