"""Host disk watermark checks, SQLite volume cache, and low-frequency scanner."""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from sqlalchemy import delete, func, select

from app.config import Settings
from app.db.database import Database, as_utc, to_naive_utc
from app.db.models import VolumeUsageCache
from app.runtime.base import BackendError, ManagedVolume, RuntimeBackend, VolumeMeasurement
from app.runtime.docker_probe import retrieve_exception

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HostDiskStatus:
    """Control-plane host disk status measured strictly on ``DATA_DIR``."""

    path: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    used_percent: float
    warn_percent: int
    crit_percent: int
    level: Literal["ok", "warn", "crit"]


def read_host_disk(
    data_dir: Path, *, warn_pct: int, crit_pct: int
) -> HostDiskStatus:
    """Read host disk capacity via ``shutil.disk_usage(data_dir)`` (P2-3 verified)."""
    target = data_dir
    while not target.exists() and target != target.parent:
        target = target.parent
    usage = shutil.disk_usage(target)
    used_percent = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
    level: Literal["ok", "warn", "crit"]
    if used_percent >= crit_pct:
        level = "crit"
    elif used_percent >= warn_pct:
        level = "warn"
    else:
        level = "ok"
    return HostDiskStatus(
        path=str(data_dir),
        total_bytes=usage.total,
        used_bytes=usage.used,
        free_bytes=usage.free,
        used_percent=used_percent,
        warn_percent=warn_pct,
        crit_percent=crit_pct,
        level=level,
    )


@dataclass(frozen=True, slots=True)
class VolumeCacheEntry:
    """Persisted row from ``volume_usage_cache``."""

    user_id: str
    volume_name: str
    bytes_used: int | None
    file_count: int | None
    fs_total_bytes: int | None
    fs_free_bytes: int | None
    scan_ms: int | None
    error: str | None
    scanned_at: datetime


def _to_cache_entry(row: VolumeUsageCache) -> VolumeCacheEntry:
    return VolumeCacheEntry(
        user_id=row.user_id,
        volume_name=row.volume_name,
        bytes_used=row.bytes_used,
        file_count=row.file_count,
        fs_total_bytes=row.fs_total_bytes,
        fs_free_bytes=row.fs_free_bytes,
        scan_ms=row.scan_ms,
        error=row.error,
        scanned_at=as_utc(row.scanned_at) or datetime.now(timezone.utc),
    )


class VolumeUsageStore:
    """SQLite persistence for personal volume measurements."""

    def __init__(
        self,
        database: Database,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = database
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now_naive(self, now: datetime | None = None) -> datetime:
        dt = now if now is not None else self._clock()
        return to_naive_utc(dt)

    async def upsert(
        self, measurement: VolumeMeasurement, *, scanned_at: datetime | None = None
    ) -> None:
        ts = self._now_naive(scanned_at)
        async with self._db.session_factory() as session:
            row = await session.get(VolumeUsageCache, measurement.user_id)
            if row is None:
                row = VolumeUsageCache(
                    user_id=measurement.user_id,
                    volume_name=measurement.volume_name,
                    bytes_used=measurement.bytes_used,
                    file_count=measurement.file_count,
                    fs_total_bytes=measurement.fs_total_bytes,
                    fs_free_bytes=measurement.fs_free_bytes,
                    scan_ms=measurement.scan_ms,
                    error=None,
                    scanned_at=ts,
                )
                session.add(row)
            else:
                row.volume_name = measurement.volume_name
                row.bytes_used = measurement.bytes_used
                row.file_count = measurement.file_count
                row.fs_total_bytes = measurement.fs_total_bytes
                row.fs_free_bytes = measurement.fs_free_bytes
                row.scan_ms = measurement.scan_ms
                row.error = None
                row.scanned_at = ts
            await session.commit()

    async def record_error(
        self,
        user_id: str,
        volume_name: str,
        error: str,
        *,
        scanned_at: datetime | None = None,
    ) -> None:
        ts = self._now_naive(scanned_at)
        clipped = error[:500]
        async with self._db.session_factory() as session:
            row = await session.get(VolumeUsageCache, user_id)
            if row is None:
                session.add(
                    VolumeUsageCache(
                        user_id=user_id,
                        volume_name=volume_name,
                        error=clipped,
                        scanned_at=ts,
                    )
                )
            else:
                row.volume_name = volume_name
                row.error = clipped
                row.scanned_at = ts
            await session.commit()

    async def delete(self, user_id: str) -> bool:
        async with self._db.session_factory() as session:
            result = await session.execute(
                delete(VolumeUsageCache).where(VolumeUsageCache.user_id == user_id)
            )
            await session.commit()
        return int(result.rowcount or 0) > 0

    async def list_all(self) -> dict[str, VolumeCacheEntry]:
        async with self._db.session_factory() as session:
            rows = (await session.scalars(select(VolumeUsageCache))).all()
        return {row.user_id: _to_cache_entry(row) for row in rows}

    async def latest_scanned_at(self) -> datetime | None:
        async with self._db.session_factory() as session:
            val = await session.scalar(select(func.max(VolumeUsageCache.scanned_at)))
        if val is None:
            return None
        if isinstance(val, str):
            return as_utc(datetime.fromisoformat(val))
        return as_utc(val)

    async def prune_missing(self, active_user_ids: set[str]) -> int:
        async with self._db.session_factory() as session:
            if not active_user_ids:
                result = await session.execute(delete(VolumeUsageCache))
            else:
                result = await session.execute(
                    delete(VolumeUsageCache).where(
                        VolumeUsageCache.user_id.not_in(active_user_ids)
                    )
                )
            await session.commit()
        return int(result.rowcount or 0)


class VolumeScanner:
    """Low-frequency background and cooldown-gated manual scanner for personal volumes."""

    def __init__(
        self,
        runtime: RuntimeBackend,
        store: VolumeUsageStore | None,
        settings: Settings,
        *,
        image_resolver: Callable[[], str | None],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._runtime = runtime
        self._store = store
        self._settings = settings
        self._image_resolver = image_resolver
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._interval = timedelta(minutes=settings.volume_scan_interval_minutes)
        self._cooldown = timedelta(seconds=settings.volume_scan_cooldown_seconds)
        self._loop_task: asyncio.Task[None] | None = None
        self._manual_task: asyncio.Task[None] | None = None
        self._scan_lock = asyncio.Lock()
        self._scanning = False
        self._last_scan_at: datetime | None = None
        self._last_error: str | None = None

    def attach_store(self, store: VolumeUsageStore) -> None:
        self._store = store

    @property
    def running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    @property
    def scanning(self) -> bool:
        return self._scanning or self._scan_lock.locked()

    def start(self) -> None:
        if self.running:
            return
        task = asyncio.create_task(self.run(), name="openharness-volume-scanner")
        task.add_done_callback(retrieve_exception)
        self._loop_task = task

    async def aclose(self) -> None:
        for attr in ("_loop_task", "_manual_task"):
            task = getattr(self, attr)
            setattr(self, attr, None)
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.warning("volume scanner task ended with %s", type(exc).__name__)

    async def _initial_delay_seconds(self) -> float:
        """Skip an immediate full scan on gateway restart when cache is still fresh."""
        if self._store is None:
            return 0.0
        try:
            latest = await self._store.latest_scanned_at()
        except Exception as exc:  # noqa: BLE001
            logger.warning("volume scanner could not read cache freshness: %s", type(exc).__name__)
            return 0.0
        if latest is None:
            return 0.0
        age = self._clock() - latest
        if age < self._interval:
            return max(0.0, (self._interval - age).total_seconds())
        return 0.0

    async def run(self) -> None:
        try:
            delay = await self._initial_delay_seconds()
            if delay > 0:
                logger.info(
                    "volume scanner deferring initial scan for %.0fs (cache fresh)", delay
                )
                await asyncio.sleep(delay)
            while True:
                await self._guarded_scan()
                await asyncio.sleep(self._interval.total_seconds())
        except asyncio.CancelledError:
            pass

    async def _guarded_scan(self) -> None:
        try:
            await self.scan_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._last_error = type(exc).__name__
            logger.warning("volume scan pass failed: %s", self._last_error)

    async def scan_once(self) -> int:
        """Probe every managed personal volume with bounded concurrency."""
        if self._store is None:
            return 0
        async with self._scan_lock:
            self._scanning = True
            self._last_error = None
            try:
                volumes = await self._runtime.list_managed_volumes()
            except NotImplementedError:
                return 0
            try:
                await self._store.prune_missing({v.user_id for v in volumes})
                if not volumes:
                    self._last_scan_at = self._clock()
                    return 0
                image = self._settings.volume_probe_image or await asyncio.to_thread(
                    self._image_resolver
                )
                if not image:
                    self._last_error = "no probe image available"
                    return 0
                sem = asyncio.Semaphore(max(1, min(self._settings.docker_concurrency, 2)))
                scanned = 0

                async def probe_one(vol: ManagedVolume) -> None:
                    nonlocal scanned
                    async with sem:
                        try:
                            measurement = await self._runtime.measure_volume(
                                vol.user_id,
                                image=image,
                                timeout=self._settings.volume_probe_timeout_seconds,
                            )
                            await self._store.upsert(measurement, scanned_at=self._clock())
                            scanned += 1
                        except BackendError as exc:
                            await self._store.record_error(
                                vol.user_id,
                                vol.name,
                                type(exc).__name__,
                                scanned_at=self._clock(),
                            )
                        except Exception as exc:  # noqa: BLE001
                            await self._store.record_error(
                                vol.user_id,
                                vol.name,
                                type(exc).__name__,
                                scanned_at=self._clock(),
                            )

                await asyncio.gather(*(probe_one(vol) for vol in volumes))
                self._last_scan_at = self._clock()
                return scanned
            except NotImplementedError:
                return 0
            except BackendError as exc:
                self._last_error = type(exc).__name__
                logger.warning("volume scan could not list volumes: %s", exc)
                return 0
            finally:
                self._scanning = False

    async def cooldown_remaining_seconds(self) -> int:
        ref = self._last_scan_at
        if ref is None and self._store is not None:
            try:
                ref = await self._store.latest_scanned_at()
            except Exception:  # noqa: BLE001
                ref = None
        if ref is None:
            return 0
        elapsed = self._clock() - ref
        if elapsed < timedelta(0):
            return 0
        rem = self._cooldown - elapsed
        return max(0, int(rem.total_seconds()))

    async def trigger_manual_scan(self) -> tuple[bool, str, int]:
        """Start an asynchronous scan unless one is running or cooling down."""
        if self.scanning or (self._manual_task is not None and not self._manual_task.done()):
            return False, "already_running", 0
        remaining = await self.cooldown_remaining_seconds()
        if remaining > 0:
            return False, "cooldown", remaining
        self._last_scan_at = self._clock()
        task = asyncio.create_task(self._guarded_scan(), name="openharness-manual-volume-scan")
        task.add_done_callback(retrieve_exception)
        self._manual_task = task
        return True, "started", 0

    async def status(self) -> dict[str, object]:
        last_at = self._last_scan_at
        if last_at is None and self._store is not None:
            try:
                last_at = await self._store.latest_scanned_at()
            except Exception:  # noqa: BLE001
                last_at = None
        remaining = await self.cooldown_remaining_seconds()
        return {
            "enabled": self._settings.volume_scan_enabled,
            "scanning": self.scanning,
            "last_scan_at": last_at.isoformat() if last_at is not None else None,
            "last_error": self._last_error,
            "interval_minutes": self._settings.volume_scan_interval_minutes,
            "cooldown_seconds": self._settings.volume_scan_cooldown_seconds,
            "cooldown_remaining_seconds": remaining,
        }
