"""Local accounts in the phase-1 ``User`` / ``Role`` tables.

Password hashing always goes through ``asyncio.to_thread``. A missing account
still runs ``verify`` against a dummy encoding so the ``401`` path does the
same CPU work as a wrong password.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.auth.base import (
    PROFILE_LIMITS,
    AuthProvider,
    SelfRegistrationProvider,
    UserAdminProvider,
    UserIdentity,
    UserInfo,
    IdentityNumberTakenError,
    id_number_check_digit_ok,
    normalize_id_number,
)
from app.auth.identity_numbers import IdentityNumbers, mask_id_number
from app.auth.passwords import PasswordHasher, build_hasher
from app.auth.tokens import resolve_identity_secret
from app.config import Settings
from app.db.database import Database, as_utc
from app.db.models import AuditLog, Role, User

logger = logging.getLogger(__name__)

_ROLE_MAX = 64
_PASSWORD_MIN = 8
_PHONE = re.compile(r"^1[0-9]{10}$")
_PASSWORD_MAX = 1024
# Caps concurrent argon2/scrypt work so a login burst cannot fill the default
# thread pool. Aligned with ``docker_concurrency`` [规划配置值].
_PASSWORD_HASH_CONCURRENCY = 4


def _profile_field(name: str, value: str) -> str | None:
    """One profile value, trimmed; blank means "not set" (``NULL``)."""
    value = value.strip()
    if len(value) > PROFILE_LIMITS[name]:
        raise ValueError(f"{name} is too long")
    return value or None


class LocalDBAuth(AuthProvider, UserAdminProvider, SelfRegistrationProvider):
    """Local ID-number and password authentication."""

    def __init__(
        self,
        database: Database,
        settings: Settings,
        hasher: PasswordHasher | None = None,
        hash_concurrency: int = _PASSWORD_HASH_CONCURRENCY,
    ) -> None:
        self._db = database
        self._settings = settings
        self._hasher = hasher if hasher is not None else build_hasher(settings.password_hasher)
        self._numbers = IdentityNumbers(resolve_identity_secret(settings))
        self._hash_concurrency = hash_concurrency
        self._hash_slots: asyncio.Semaphore | None = None
        self._dummy: str | None = None

    def _slots(self) -> asyncio.Semaphore:
        # Created on first use so the semaphore binds to the running loop.
        if self._hash_slots is None:
            self._hash_slots = asyncio.Semaphore(self._hash_concurrency)
        return self._hash_slots

    async def _hash(self, password: str) -> str:
        async with self._slots():
            return await asyncio.to_thread(self._hasher.hash, password)

    async def _verify(self, password: str, hashed: str) -> bool:
        async with self._slots():
            return await asyncio.to_thread(self._hasher.verify, password, hashed)

    async def warmup(self) -> None:
        """Build the dummy hash off the event loop, once per process."""
        if self._dummy is None:
            self._dummy = await self._hash(secrets.token_urlsafe(32))

    async def authenticate(self, id_number: str, password: str) -> UserIdentity | None:
        await self.warmup()
        number = normalize_id_number(id_number)
        user = None
        if number is not None and id_number_check_digit_ok(number):
            async with self._db.session_factory() as session:
                user = await session.scalar(
                    select(User).where(User.id_number_lookup == self._numbers.lookup(number))
                    .options(selectinload(User.role))
                )
        stored = user.password_hash if user is not None else self._dummy
        if stored is None:
            raise RuntimeError("password hasher was not warmed up")
        matched = await self._verify(password, stored)
        if user is None or not matched:
            await self._audit(actor=None, action="auth.login_failed", target=None)
            return None
        if user.is_disabled:
            await self._audit(actor=user.id, action="auth.login_disabled", target=user.id)
            return None
        await self._audit(actor=user.id, action="auth.login", target=user.id, touch_login=True)
        return self._identity(user)

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        async with self._db.session_factory() as session:
            user = await session.scalar(
                select(User).where(User.id == user_id).options(selectinload(User.role))
            )
            if user is None or user.is_disabled:
                return None
            return self._identity(user)

    async def create_user(
        self,
        *,
        id_number: str,
        password: str,
        role: str,
        full_name: str,
        department: str,
        phone: str,
        is_admin: bool = False,
        is_disabled: bool = False,
    ) -> UserIdentity:
        profile = {
            "full_name": _profile_field("full_name", full_name),
            "department": _profile_field("department", department),
            "phone": _profile_field("phone", phone),
        }
        if not profile["full_name"]:
            raise ValueError("请填写姓名。")
        if not profile["department"]:
            raise ValueError("请填写部门。")
        if not _PHONE.fullmatch(profile["phone"] or ""):
            raise ValueError("手机号应为 1 开头的 11 位数字。")
        return await self._insert_account(
            id_number=id_number, password=password, role=role, profile=profile, is_admin=is_admin, is_disabled=is_disabled,
        )

    async def _insert_account(
        self,
        *,
        id_number: str,
        password: str,
        role: str,
        profile: dict[str, str | None],
        is_admin: bool,
        is_disabled: bool = False,
    ) -> UserIdentity:
        number = normalize_id_number(id_number)
        if number is None:
            raise ValueError("身份证号应为 18 位，最后一位是数字或 X。")
        if not id_number_check_digit_ok(number):
            raise ValueError("身份证号不正确，请核对后重新输入。")
        if not _PASSWORD_MIN <= len(password) <= _PASSWORD_MAX:
            raise ValueError("密码至少 8 位。")
        if not role or len(role) > _ROLE_MAX:
            raise ValueError("role is required")
        user_id = _new_account_id()
        if len(user_id) > self._settings.max_user_len:
            raise ValueError("MAX_USER_LEN must allow a 32-character account ID")
        lookup = self._numbers.lookup(number)
        await self.warmup()
        password_hash = await self._hash(password)
        async with self._db.session_factory() as session:
            role_row = await session.scalar(select(Role).where(Role.name == role))
            if role_row is None:
                role_row = Role(name=role, display_name=role, description="")
                session.add(role_row)
                await session.flush()
            session.add(
                User(
                    id=user_id,
                    id_number_encrypted=self._numbers.encrypt(number, user_id),
                    id_number_lookup=lookup,
                    password_hash=password_hash,
                    role_id=role_row.id,
                    is_admin=is_admin,
                    is_disabled=is_disabled,
                    created_at=datetime.now(timezone.utc),
                    **profile,
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if await session.scalar(select(User.id).where(User.id_number_lookup == lookup)):
                    raise IdentityNumberTakenError("该身份证号已注册。") from None
                raise
        return UserIdentity(user_id, mask_id_number(number), role, is_admin, profile.get("full_name"))

    async def registration_ready(self) -> bool:
        async with self._db.session_factory() as session:
            administrator = await session.scalar(
                select(User.id).where(User.is_admin.is_(True), User.is_disabled.is_(False)).limit(1)
            )
        return administrator is not None

    async def register(
        self,
        *,
        id_number: str,
        password: str,
        full_name: str,
        department: str,
        phone: str,
        role: str,
        is_disabled: bool = False,
    ) -> UserIdentity:
        identity = await self.create_user(
            id_number=id_number, password=password, full_name=full_name, department=department,
            phone=phone, role=role, is_disabled=is_disabled,
        )
        await self._audit(actor=identity.user_id, action="auth.register", target=identity.user_id)
        return identity

    async def list_users(self) -> list[UserInfo]:
        async with self._db.session_factory() as session:
            rows = (
                await session.scalars(
                    # Show recent accounts first for registration review.
                    select(User).options(selectinload(User.role)).order_by(User.created_at.desc(), User.id)
                )
            ).all()
            return [self._info(row) for row in rows]

    async def update_user(
        self,
        user_id: str,
        *,
        role: str | None = None,
        is_admin: bool | None = None,
        is_disabled: bool | None = None,
        password: str | None = None,
        full_name: str | None = None,
        department: str | None = None,
        phone: str | None = None,
    ) -> UserInfo | None:
        if role is not None and (not role or len(role) > _ROLE_MAX):
            raise ValueError("role is required")
        if password is not None and (not password or len(password) > _PASSWORD_MAX):
            raise ValueError("password is required")
        # Hash off the event loop and before the transaction opens.
        password_hash = await self._hash(password) if password is not None else None
        async with self._db.session_factory() as session:
            user = await session.scalar(
                select(User).where(User.id == user_id).options(selectinload(User.role))
            )
            if user is None:
                return None
            if role is not None and role != user.role.name:
                role_row = await session.scalar(select(Role).where(Role.name == role))
                if role_row is None:
                    role_row = Role(name=role, display_name=role, description="")
                    session.add(role_row)
                    await session.flush()
                user.role_id = role_row.id
            if is_admin is not None:
                user.is_admin = is_admin
            if is_disabled is not None:
                user.is_disabled = is_disabled
            if password_hash is not None:
                user.password_hash = password_hash
            for name, value in (("full_name", full_name), ("department", department), ("phone", phone)):
                if value is not None:
                    setattr(user, name, _profile_field(name, value))
            await session.commit()
            # ``user.role`` still points at the row loaded before the change.
            return self._info(user, role=role)

    async def bootstrap_admin(self, *, role: str = "admin") -> UserIdentity | None:
        """Create an admin when the bootstrap credentials are set and no active admin exists."""
        id_number = self._settings.bootstrap_admin_id_number
        password = self._settings.bootstrap_admin_password
        if not id_number or not password or await self.registration_ready():
            return None
        identity = await self._insert_account(
            id_number=id_number, password=password, role=role, is_admin=True,
            profile={"full_name": "管理员"},
        )
        logger.info("bootstrapped admin user_id=%s", identity.user_id)
        return identity

    async def _audit(
        self,
        *,
        actor: str | None,
        action: str,
        target: str | None,
        touch_login: bool = False,
    ) -> None:
        # ``detail`` stays empty: it must never receive a password or token.
        async with self._db.session_factory() as session:
            if touch_login and actor is not None:
                user = await session.scalar(select(User).where(User.id == actor))
                if user is not None:
                    user.last_login_at = datetime.now(timezone.utc)
            session.add(
                AuditLog(
                    actor_user_id=actor,
                    action=action,
                    target=target,
                    detail=None,
                )
            )
            await session.commit()

    def _identity(self, user: User) -> UserIdentity:
        return UserIdentity(
            user_id=user.id,
            id_number_masked=self._numbers.mask(user.id_number_encrypted, user.id),
            role=user.role.name,
            is_admin=bool(user.is_admin),
            full_name=user.full_name,
        )

    def _info(self, user: User, *, role: str | None = None) -> UserInfo:
        return UserInfo(
            user_id=user.id,
            id_number_masked=self._numbers.mask(user.id_number_encrypted, user.id),
            role=role if role is not None else user.role.name,
            is_admin=bool(user.is_admin),
            is_disabled=bool(user.is_disabled),
            created_at=as_utc(user.created_at),
            last_login_at=as_utc(user.last_login_at),
            full_name=user.full_name,
            department=user.department,
            phone=user.phone,
        )


def _new_account_id() -> str:
    return secrets.token_hex(16)
