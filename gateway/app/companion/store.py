"""SQLite persistence for paired local companion devices (Windows / Linux only)."""

from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.companion.tokens import (
    PAIRING_TOKEN_PREFIX,
    generate_pairing_token,
    hash_pairing_token,
)
from app.db.database import Database, as_utc
from app.db.models import CompanionDevice

SUPPORTED_PLATFORMS = frozenset({"windows", "linux"})
_DEVICE_NAME_MAX = 128


@dataclass(frozen=True, slots=True)
class CompanionDeviceRecord:
    """Public metadata for one paired companion device (never carries token_hash)."""

    id: int
    user_id: str
    device_name: str
    platform: str
    created_at: datetime
    last_seen_at: datetime | None
    revoked_at: datetime | None


def _to_record(row: CompanionDevice) -> CompanionDeviceRecord:
    return CompanionDeviceRecord(
        id=row.id,
        user_id=row.user_id,
        device_name=row.device_name,
        platform=row.platform,
        created_at=as_utc(row.created_at) or datetime.now(timezone.utc),
        last_seen_at=as_utc(row.last_seen_at),
        revoked_at=as_utc(row.revoked_at),
    )


def validate_platform(platform: str) -> str:
    """Validate companion OS target: only ``windows`` and ``linux`` are supported."""
    normalized = platform.strip().lower()
    if normalized not in SUPPORTED_PLATFORMS:
        raise ValueError("companion only supports windows or linux")
    return normalized


class CompanionStore:
    """Persistence slot for ``companion_devices`` (one active pairing per user)."""

    def __init__(
        self,
        database: Database,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = database
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now_naive(self) -> datetime:
        return self._clock().astimezone(timezone.utc).replace(tzinfo=None)

    async def issue_pairing(
        self,
        user_id: str,
        *,
        platform: str = "windows",
        device_name: str = "",
    ) -> tuple[str, CompanionDeviceRecord]:
        """Issue or rotate the active pairing token for ``user_id``."""
        clean_platform = validate_platform(platform)
        clean_name = device_name.strip()[:_DEVICE_NAME_MAX]
        raw_token = generate_pairing_token()
        digest = hash_pairing_token(raw_token)
        now = self._now_naive()

        async with self._db.session_factory() as session:
            await session.execute(
                update(CompanionDevice)
                .where(
                    CompanionDevice.user_id == user_id,
                    CompanionDevice.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            row = CompanionDevice(
                user_id=user_id,
                token_hash=digest,
                device_name=clean_name,
                platform=clean_platform,
                created_at=now,
                last_seen_at=None,
                revoked_at=None,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)

        return raw_token, _to_record(row)

    async def revoke_active(self, user_id: str) -> bool:
        """Revoke the active pairing for ``user_id``; returns whether one was active."""
        now = self._now_naive()
        async with self._db.session_factory() as session:
            result = await session.execute(
                update(CompanionDevice)
                .where(
                    CompanionDevice.user_id == user_id,
                    CompanionDevice.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            await session.commit()
        return int(result.rowcount or 0) > 0

    async def get_active_device(self, user_id: str) -> CompanionDeviceRecord | None:
        """Return the active paired device metadata for ``user_id``, if any."""
        async with self._db.session_factory() as session:
            row = (
                await session.scalars(
                    select(CompanionDevice)
                    .where(
                        CompanionDevice.user_id == user_id,
                        CompanionDevice.revoked_at.is_(None),
                    )
                    .order_by(CompanionDevice.id.desc())
                    .limit(1)
                )
            ).first()
        return _to_record(row) if row is not None else None

    async def has_active_device(self, user_id: str) -> bool:
        """True when ``user_id`` currently holds an unrevoked pairing."""
        async with self._db.session_factory() as session:
            device_id = (
                await session.scalars(
                    select(CompanionDevice.id)
                    .where(
                        CompanionDevice.user_id == user_id,
                        CompanionDevice.revoked_at.is_(None),
                    )
                    .limit(1)
                )
            ).first()
        return device_id is not None

    async def verify_pairing_token(self, raw_token: str | None) -> CompanionDeviceRecord | None:
        """Validate a bearer pairing token and return its active device record."""
        if not raw_token or not raw_token.startswith(PAIRING_TOKEN_PREFIX):
            return None
        digest = hash_pairing_token(raw_token)
        async with self._db.session_factory() as session:
            row = (
                await session.scalars(
                    select(CompanionDevice)
                    .where(
                        CompanionDevice.token_hash == digest,
                        CompanionDevice.revoked_at.is_(None),
                    )
                    .limit(1)
                )
            ).first()
        if row is None or not hmac.compare_digest(row.token_hash, digest):
            return None
        if row.platform not in SUPPORTED_PLATFORMS:
            return None
        return _to_record(row)

    async def touch_device(
        self,
        device_id: int,
        *,
        platform: str | None = None,
        device_name: str | None = None,
    ) -> None:
        """Update ``last_seen_at`` (and optional validated metadata) for a device."""
        values: dict[str, object] = {"last_seen_at": self._now_naive()}
        if platform is not None:
            values["platform"] = validate_platform(platform)
        if device_name is not None:
            values["device_name"] = device_name.strip()[:_DEVICE_NAME_MAX]
        async with self._db.session_factory() as session:
            await session.execute(
                update(CompanionDevice)
                .where(
                    CompanionDevice.id == device_id,
                    CompanionDevice.revoked_at.is_(None),
                )
                .values(**values)
            )
            await session.commit()
