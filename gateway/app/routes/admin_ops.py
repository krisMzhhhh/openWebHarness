"""Controlled Layer 13a operations routes: container sleep/restart/force-stop/remove-shell,
redacted tail logs, role-scoped idle sleep, host disk/volume storage views, and gated
personal volume cleanup.

Decoupling: communicates only through ``RuntimeBackend``, ``ActivityTracker``,
``RunDurationStore``, ``VolumeUsageStore``, ``VolumeScanner``, ``AuditStore``,
``PresetInjector``, and ``AuthProvider``. Never imports ``docker``,
``sqlalchemy``, or database models directly.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response

from app.audit import record_audit
from app.auth.base import UserIdentity
from app.presets.manager import PresetLoadError
from app.routes.common import (
    NO_STORE,
    audit_store,
    iso_or_none,
    json_error,
    read_json_object,
    render_user_spec,
    require_admin,
)
from app.routes.portal import map_launch_error
from app.runtime.activity import ActivityTracker
from app.runtime.base import (
    DEFAULT_ADMIN_LOG_LINES,
    MAX_ADMIN_LOG_LINES,
    BackendError,
    ContainerShellExistsError,
    ContainerStillRunningError,
    NotFoundError,
    RuntimeBackend,
    StateStore,
    UnmanagedVolumeError,
    container_name,
    is_user_id,
    volume_name,
)
from app.runtime.duration import RunDurationStore, safe_record_start, safe_record_stop
from app.runtime.safe_sleep import SafeSleepOutcome, safe_sleep_container
from app.runtime.volumes import VolumeScanner, VolumeUsageStore, read_host_disk

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin-ops"])

_SKIP_MESSAGES: dict[SafeSleepOutcome, str] = {
    SafeSleepOutcome.NOT_RUNNING: "容器未在运行中",
    SafeSleepOutcome.NOT_IDLE_YET: "容器未满足空闲条件",
    SafeSleepOutcome.IN_FLIGHT: "仍有请求正在处理中，已跳过休眠",
    SafeSleepOutcome.BUSY: "DSH 正在运行会话任务，已跳过休眠",
    SafeSleepOutcome.UNKNOWN: "无法确认 DSH 会话是否空闲，按 Fail-Closed 策略跳过",
    SafeSleepOutcome.CHANGED: "探测期间产生了新活动，已跳过休眠",
}
_STOPPED_SHELL_STATES = frozenset({"exited", "created", "dead"})


def _ops_deps(
    app: FastAPI,
) -> tuple[RuntimeBackend, ActivityTracker] | Response:
    runtime: RuntimeBackend | None = getattr(app.state, "runtime", None)
    tracker: ActivityTracker | None = getattr(app.state, "activity", None)
    if runtime is None or tracker is None:
        return json_error(503, "runtime unavailable")
    return runtime, tracker


async def _require_target_admin(request: Request, user_id: str) -> UserIdentity | Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    max_len = request.app.state.settings.max_user_len
    if not is_user_id(user_id, max_len=max_len):
        return json_error(404, "unknown user")
    return admin


async def _stop_if_idle(
    app: FastAPI,
    runtime: RuntimeBackend,
    tracker: ActivityTracker,
    user_id: str,
    actor: str,
    *,
    restarting: bool = False,
) -> Response | None:
    try:
        result = await safe_sleep_container(
            runtime,
            tracker,
            user_id,
            reason="admin_restart" if restarting else "admin_sleep",
            actor=actor,
            audit=audit_store(app),
            duration=getattr(app.state, "duration", None),
            handshake=getattr(app.state, "handshake", None),
            audit_action="admin.container_restart_stop" if restarting else "admin.container_sleep",
        )
    except BackendError as exc:
        logger.warning("admin stop failed user=%s: %s", user_id, exc)
        return json_error(503, "容器停机失败，请稍后重试")
    if result.outcome is SafeSleepOutcome.STOPPED:
        return None
    return JSONResponse(
        {
            "detail": _SKIP_MESSAGES.get(result.outcome, "容器当前不可休眠"),
            "outcome": result.outcome.value,
        },
        status_code=409,
        headers=NO_STORE,
    )


@router.post("/api/admin/containers/{user_id}/sleep")
async def sleep_container(user_id: str, request: Request) -> Response:
    admin = await _require_target_admin(request, user_id)
    if isinstance(admin, Response):
        return admin
    deps = _ops_deps(request.app)
    if isinstance(deps, Response):
        return deps
    runtime, tracker = deps

    error = await _stop_if_idle(request.app, runtime, tracker, user_id, admin.user_id)
    if error is not None:
        return error
    return JSONResponse({"status": "stopped", "user_id": user_id}, headers=NO_STORE)


@router.post("/api/admin/containers/{user_id}/restart")
async def restart_container(user_id: str, request: Request) -> Response:
    admin = await _require_target_admin(request, user_id)
    if isinstance(admin, Response):
        return admin
    deps = _ops_deps(request.app)
    if isinstance(deps, Response):
        return deps
    runtime, tracker = deps

    injector = getattr(request.app.state, "preset_injector", None)
    if injector is None:
        return json_error(503, "preset injector unavailable")

    identity = await request.app.state.auth.get_identity(user_id)
    if identity is None:
        return json_error(409, "账号不存在或已停用，无法重启容器")
    role = identity.role
    try:
        spec = await render_user_spec(request.app, injector, role, user_id)
    except (BackendError, OSError, ValueError) as exc:
        logger.warning("restart preflight failed user=%s: %s", user_id, type(exc).__name__)
        return json_error(503, "启动配置准备失败，未停止容器，请检查角色预设")

    error = await _stop_if_idle(request.app, runtime, tracker, user_id, admin.user_id, restarting=True)
    if error is not None:
        return error

    duration: RunDurationStore | None = getattr(request.app.state, "duration", None)
    state_store: StateStore | None = getattr(request.app.state, "state_store", None)
    try:
        await runtime.ensure_running(user_id, role=role, spec=spec)
        await safe_record_start(
            duration,
            user_id,
            container_name=container_name(user_id),
            role=role,
        )
        if state_store is not None:
            await state_store.touch(user_id)
    except (BackendError, PresetLoadError) as exc:
        status_code, _title, message = map_launch_error(exc)
        return json_error(status_code, f"容器已停止，重新启动失败。{message}")

    await record_audit(
        audit_store(request.app),
        actor=admin.user_id,
        action="admin.container_restart",
        target=user_id,
        detail=f"role={role}",
    )
    return JSONResponse(
        {"status": "restarted", "user_id": user_id, "role": role},
        headers=NO_STORE,
    )


@router.post("/api/admin/containers/{user_id}/force-stop")
async def force_stop_container(user_id: str, request: Request) -> Response:
    admin = await _require_target_admin(request, user_id)
    if isinstance(admin, Response):
        return admin
    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload
    if payload.get("confirm") is not True:
        return json_error(400, "强制停止需要明确确认")
    reason_raw = payload.get("reason")
    if reason_raw is not None and not isinstance(reason_raw, str):
        return json_error(400, "invalid request")
    reason = reason_raw.strip()[:200] if isinstance(reason_raw, str) else ""

    deps = _ops_deps(request.app)
    if isinstance(deps, Response):
        return deps
    runtime, tracker = deps

    try:
        await runtime.stop(user_id)
    except BackendError as exc:
        logger.warning("admin force stop failed user=%s: %s", user_id, exc)
        return json_error(503, "强制停止失败，请稍后重试")

    runtime.invalidate_ready(user_id)
    handshake = getattr(request.app.state, "handshake", None)
    if handshake is not None:
        handshake.invalidate(user_id)
    await tracker.stopped(user_id)
    await safe_record_stop(
        getattr(request.app.state, "duration", None),
        user_id,
        reason="admin_force_stop",
        stopped_at=tracker.now(),
    )
    await record_audit(
        audit_store(request.app),
        actor=admin.user_id,
        action="admin.container_force_stop",
        target=user_id,
        detail=f"reason={reason}" if reason else "reason=admin_force_stop",
    )
    return JSONResponse({"status": "force_stopped", "user_id": user_id}, headers=NO_STORE)


@router.post("/api/admin/containers/{user_id}/remove-shell")
async def remove_container_shell(user_id: str, request: Request) -> Response:
    admin = await _require_target_admin(request, user_id)
    if isinstance(admin, Response):
        return admin
    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload
    if payload.get("confirm") is not True:
        return json_error(400, "删除容器壳需要明确确认")

    deps = _ops_deps(request.app)
    if isinstance(deps, Response):
        return deps
    runtime, tracker = deps

    try:
        await runtime.remove(user_id)
    except ContainerStillRunningError:
        return json_error(409, "容器仍在运行中，请先休眠或强制停止")
    except BackendError as exc:
        logger.warning("admin remove shell failed user=%s: %s", user_id, exc)
        return json_error(503, "删除容器壳失败，请稍后重试")

    runtime.invalidate_ready(user_id)
    handshake = getattr(request.app.state, "handshake", None)
    if handshake is not None:
        handshake.invalidate(user_id)
    await tracker.removed(user_id)
    await record_audit(
        audit_store(request.app),
        actor=admin.user_id,
        action="admin.container_remove_shell",
        target=user_id,
        detail="volume_kept=true",
    )
    return JSONResponse({"status": "removed", "user_id": user_id}, headers=NO_STORE)


@router.get("/api/admin/containers/{user_id}/logs")
async def container_logs(
    user_id: str,
    request: Request,
    lines: int = Query(DEFAULT_ADMIN_LOG_LINES, ge=1, le=MAX_ADMIN_LOG_LINES),
) -> Response:
    admin = await _require_target_admin(request, user_id)
    if isinstance(admin, Response):
        return admin
    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    if runtime is None:
        return json_error(503, "runtime unavailable")
    try:
        text, truncated = await runtime.read_redacted_tail_logs(user_id, lines=lines)
    except NotFoundError:
        return json_error(404, "容器不存在")
    except BackendError as exc:
        logger.warning("admin read logs failed user=%s: %s", user_id, exc)
        return json_error(503, "读取容器日志失败")

    await record_audit(
        audit_store(request.app),
        actor=admin.user_id,
        action="admin.container_logs",
        target=user_id,
        detail=f"lines={lines}",
    )
    return JSONResponse(
        {
            "user_id": user_id,
            "lines": lines,
            "truncated": truncated,
            "logs": text,
        },
        headers=NO_STORE,
    )


@router.post("/api/admin/roles/{role}/sleep-idle")
async def sleep_role_idle_containers(role: str, request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    clean_role = role.strip()
    if not clean_role or len(clean_role) > 64:
        return json_error(400, "invalid role")
    deps = _ops_deps(request.app)
    if isinstance(deps, Response):
        return deps
    runtime, tracker = deps

    try:
        containers = await runtime.list_managed()
    except BackendError:
        return json_error(503, "runtime unavailable")

    targets = [c for c in containers if c.running and c.role == clean_role]
    concurrency = max(1, request.app.state.settings.docker_concurrency)
    sem = asyncio.Semaphore(concurrency)
    audit = audit_store(request.app)
    duration: RunDurationStore | None = getattr(request.app.state, "duration", None)
    handshake = getattr(request.app.state, "handshake", None)

    stopped: list[str] = []
    skipped: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []

    async def process_one(uid: str) -> None:
        async with sem:
            try:
                result = await safe_sleep_container(
                    runtime,
                    tracker,
                    uid,
                    reason="role_batch_sleep",
                    actor=admin.user_id,
                    audit=audit,
                    duration=duration,
                    handshake=handshake,
                    audit_action="container.stop",
                    audit_detail=f"reason=role_batch_sleep role={clean_role}",
                )
            except BackendError as exc:
                failed.append({"user_id": uid, "reason": type(exc).__name__})
                return
            if result.outcome is SafeSleepOutcome.STOPPED:
                stopped.append(uid)
            elif result.outcome is not SafeSleepOutcome.NOT_RUNNING:
                skipped.append({"user_id": uid, "outcome": result.outcome.value})

    await asyncio.gather(*(process_one(c.user_id) for c in targets))
    stopped.sort()
    skipped.sort(key=lambda item: item["user_id"])
    failed.sort(key=lambda item: item["user_id"])

    await record_audit(
        audit,
        actor=admin.user_id,
        action="admin.role_sleep_idle",
        target=clean_role,
        detail=f"stopped={len(stopped)} skipped={len(skipped)} failed={len(failed)}",
    )
    return JSONResponse(
        {
            "role": clean_role,
            "stopped": stopped,
            "skipped": skipped,
            "failed": failed,
        },
        headers=NO_STORE,
    )


@router.get("/api/admin/storage")
async def storage_overview(request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    settings = request.app.state.settings
    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    if runtime is None:
        return json_error(503, "runtime unavailable")

    disk = await asyncio.to_thread(
        read_host_disk,
        settings.data_dir,
        warn_pct=settings.disk_warn_used_percent,
        crit_pct=settings.disk_crit_used_percent,
    )
    try:
        volumes = await runtime.list_managed_volumes()
        containers = await runtime.list_managed()
    except NotImplementedError:
        volumes = []
        containers = []
    except BackendError:
        return json_error(503, "runtime unavailable")

    containers_by_user = {c.user_id: c for c in containers}
    volume_store: VolumeUsageStore | None = getattr(request.app.state, "volume_store", None)
    cached = await volume_store.list_all() if volume_store is not None else {}
    scanner: VolumeScanner | None = getattr(request.app.state, "volume_scanner", None)
    scanner_status = await scanner.status() if scanner is not None else None

    warn_bytes = settings.volume_warn_mb * 1024 * 1024
    items: list[dict[str, object]] = []
    for vol in volumes:
        container = containers_by_user.get(vol.user_id)
        if container is None:
            c_state = "none"
        elif container.running:
            c_state = "running"
        elif container.state in _STOPPED_SHELL_STATES:
            c_state = "stopped"
        else:
            c_state = "other"
        entry = cached.get(vol.user_id)
        bytes_used = entry.bytes_used if entry is not None else None
        items.append(
            {
                "user_id": vol.user_id,
                "volume_name": vol.name,
                "created_at": iso_or_none(vol.created_at),
                "container_state": c_state,
                "can_delete": c_state == "none",
                "bytes_used": bytes_used,
                "file_count": entry.file_count if entry is not None else None,
                "fs_total_bytes": entry.fs_total_bytes if entry is not None else None,
                "fs_free_bytes": entry.fs_free_bytes if entry is not None else None,
                "scan_ms": entry.scan_ms if entry is not None else None,
                "scanned_at": iso_or_none(entry.scanned_at) if entry is not None else None,
                "error": entry.error if entry is not None else None,
                "high_usage": bytes_used is not None and bytes_used >= warn_bytes,
            }
        )

    items.sort(
        key=lambda row: (
            row["bytes_used"] is None,
            -(int(row["bytes_used"]) if row["bytes_used"] is not None else 0),
            str(row["user_id"]),
        )
    )
    return JSONResponse(
        {
            "host_disk": {
                "path": disk.path,
                "total_bytes": disk.total_bytes,
                "used_bytes": disk.used_bytes,
                "free_bytes": disk.free_bytes,
                "used_percent": disk.used_percent,
                "warn_percent": disk.warn_percent,
                "crit_percent": disk.crit_percent,
                "level": disk.level,
            },
            "volume_warn_mb": settings.volume_warn_mb,
            "scanner": scanner_status,
            "volumes": items,
        },
        headers=NO_STORE,
    )


@router.post("/api/admin/storage/scan")
async def trigger_storage_scan(request: Request) -> Response:
    admin = await require_admin(request)
    if isinstance(admin, Response):
        return admin
    scanner: VolumeScanner | None = getattr(request.app.state, "volume_scanner", None)
    if scanner is None:
        return json_error(503, "volume scanner unavailable")
    started, status, remaining = await scanner.trigger_manual_scan()
    if started:
        await record_audit(
            audit_store(request.app),
            actor=admin.user_id,
            action="admin.volume_scan",
            target=None,
            detail="manual",
        )
        return JSONResponse({"status": "started"}, status_code=202, headers=NO_STORE)
    if status == "already_running":
        return JSONResponse(
            {"detail": "个人卷体积扫描正在进行中", "status": status},
            status_code=409,
            headers=NO_STORE,
        )
    return JSONResponse(
        {
            "detail": f"扫描过于频繁，请在 {remaining} 秒后再试",
            "status": status,
            "cooldown_remaining_seconds": remaining,
        },
        status_code=429,
        headers=NO_STORE,
    )


@router.post("/api/admin/volumes/{user_id}/delete")
async def delete_personal_volume(user_id: str, request: Request) -> Response:
    admin = await _require_target_admin(request, user_id)
    if isinstance(admin, Response):
        return admin
    payload = await read_json_object(request)
    if isinstance(payload, Response):
        return payload

    confirm_user_id = payload.get("confirm_user_id")
    reason_raw = payload.get("reason")
    if not isinstance(confirm_user_id, str) or confirm_user_id != user_id:
        return json_error(400, "确认账号 ID 不匹配")
    if not isinstance(reason_raw, str):
        return json_error(400, "请填写清理事由")
    reason = reason_raw.strip()
    if not 1 <= len(reason) <= 200:
        return json_error(400, "清理事由需在 1 到 200 个字符之间")

    runtime: RuntimeBackend | None = getattr(request.app.state, "runtime", None)
    audit = audit_store(request.app)
    if runtime is None or audit is None:
        return json_error(503, "runtime or audit unavailable")

    try:
        managed = await runtime.list_managed()
    except BackendError:
        return json_error(503, "runtime unavailable")
    if any(c.user_id == user_id for c in managed):
        return json_error(
            409,
            "目标用户仍存在容器或停止态容器壳，请先停机并删除容器壳后再清理个人卷",
        )

    # Docker and SQLite cannot share a transaction. Persist intent before touching the volume.
    operation = uuid4().hex
    detail = f"operation={operation} reason={reason}"
    try:
        await audit.record(
            actor=admin.user_id, action="volume.delete.requested", target=user_id, detail=detail
        )
    except Exception as exc:
        logger.error("volume audit unavailable user=%s: %s", user_id, type(exc).__name__)
        return json_error(503, "无法写入清卷审计，未执行删除")

    try:
        await runtime.delete_volume(user_id)
    except BackendError as exc:
        await record_audit(
            audit, actor=admin.user_id, action="volume.delete.failed", target=user_id,
            detail=f"operation={operation} error={type(exc).__name__}",
        )
        if isinstance(exc, ContainerShellExistsError):
            return json_error(409, "目标账号存在容器壳或正在启动，不能清卷")
        if isinstance(exc, NotFoundError):
            return json_error(404, "个人卷不存在")
        if isinstance(exc, UnmanagedVolumeError):
            return json_error(403, "目标卷非本平台受管个人卷")
        logger.warning("admin delete volume failed operation=%s: %s", operation, type(exc).__name__)
        return json_error(503, "清理个人卷失败")

    audit_failed = False
    try:
        await audit.record(
            actor=admin.user_id, action="volume.delete", target=user_id, detail=detail
        )
    except Exception as exc:
        audit_failed = True
        logger.error(
            "volume deleted but audit failed operation=%s user=%s: %s",
            operation, user_id, type(exc).__name__,
        )

    volume_store: VolumeUsageStore | None = getattr(request.app.state, "volume_store", None)
    if volume_store is not None:
        try:
            await volume_store.delete(user_id)
        except Exception as exc:
            logger.warning("volume cache cleanup failed user=%s: %s", user_id, type(exc).__name__)

    if audit_failed:
        return JSONResponse(
            {
                "status": "deleted",
                "operation": operation,
                "detail": f"个人卷已删除，结果审计写入失败，请勿重试。操作编号 {operation}",
            },
            status_code=500, headers=NO_STORE,
        )
    return JSONResponse(
        {
            "status": "deleted",
            "user_id": user_id,
            "volume_name": volume_name(user_id),
        },
        headers=NO_STORE,
    )
