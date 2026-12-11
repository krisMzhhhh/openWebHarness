"""Local accounts in the phase-1 ``User`` / ``Role`` tables.

Password hashing always goes through ``asyncio.to_thread``. A missing account
still runs ``verify`` against a dummy encoding so the ``401`` path does the
same CPU work as a wrong password.
"""

from __future__ import annotations

import asyncio
import logging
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
    UsernameTakenError,
    disambiguate_user_id,
    normalize_id_number,
    sanitize_user_id,
)
from app.auth.passwords import PasswordHasher, build_hasher
from app.config import Settings
from app.db.database import Database, as_utc
from app.db.models import AuditLog, Role, User

logger = logging.getLogger(__name__)

_USERNAME_MAX = 64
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
    """SQLite (or any SQLAlchemy async URL) username/password provider."""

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
        self._max_len = settings.max_user_len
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

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        await self.warmup()
        id_number = normalize_id_number(username)
        query = select(User).options(selectinload(User.role))
        if id_number is None:
            query = query.where(User.username == username)
        else:
            # Prefer the exact login if an older database contains both spellings.
            query = (
                query.where(User.username.in_({username, id_number, id_number.lower()}))
                .order_by((User.username == username).desc(), (User.username == id_number).desc())
                .limit(1)
            )
        async with self._db.session_factory() as session:
            user = await session.scalar(query)
            audit_target = user.username if user is not None else id_number or username
            stored = user.password_hash if user is not None else self._dummy
            disabled = user is not None and bool(user.is_disabled)
            disabled_user_id = user.user_id if disabled else None
            # A disabled account is not a principal, even when the password matches.
            identity = _identity(user) if user is not None and not disabled else None
        if stored is None:
            raise RuntimeError("password hasher was not warmed up")
        # Same verify call whether or not the account exists (anti-enumeration).
        matched = await self._verify(password, stored)
        if identity is None or not matched:
            action = "auth.login_disabled" if disabled and matched else "auth.login_failed"
            actor = disabled_user_id if action == "auth.login_disabled" else None
            await self._audit(actor=actor, action=action, target=audit_target)
            return None
        await self._audit(
            actor=identity.user_id,
            action="auth.login",
            target=identity.username,
            touch_login=True,
        )
        return identity

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        async with self._db.session_factory() as session:
            user = await session.scalar(
                select(User).where(User.user_id == user_id).options(selectinload(User.role))
            )
            if user is None or user.is_disabled:
                return None
            return _identity(user)

    async def create_user(
        self,
        *,
        username: str,
        password: str,
        role: str,
        is_admin: bool = False,
        is_disabled: bool = False,
        display_name: str | None = None,
        full_name: str | None = None,
        department: str | None = None,
        phone: str | None = None,
    ) -> UserIdentity:
        """Insert an account. Used by bootstrap, the admin API and sign-up; not an HTTP route."""
        if not username or len(username) > _USERNAME_MAX:
            raise ValueError("username is required")
        if not password or len(password) > _PASSWORD_MAX:
            raise ValueError("password is required")
        if not role or len(role) > _USERNAME_MAX:
            raise ValueError("role is required")
        id_number = normalize_id_number(username)
        username = id_number or username
        profile = {
            name: _profile_field(name, value)
            for name, value in (("full_name", full_name), ("department", department), ("phone", phone))
            if value is not None
        }
        await self.warmup()
        password_hash = await self._hash(password)
        async with self._db.session_factory() as session:
            if id_number is not None and id_number.endswith("X"):
                legacy_user = await session.scalar(
                    select(User.id).where(User.username == id_number.lower())
                )
                if legacy_user is not None:
                    raise UsernameTakenError("username already exists")
            role_row = await session.scalar(select(Role).where(Role.name == role))
            if role_row is None:
                role_row = Role(name=role, display_name=display_name or role, description="")
                session.add(role_row)
                await session.flush()
            user_id = await self._allocate_user_id(session, username, opaque=id_number is not None)
            session.add(
                User(
                    user_id=user_id,
                    username=username,
                    password_hash=password_hash,
                    role_id=role_row.id,
                    is_admin=is_admin,
                    is_disabled=is_disabled,
                    **profile,
                )
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise UsernameTakenError("username already exists") from exc
        return UserIdentity(
            user_id=user_id,
            username=username,
            role=role,
            is_admin=is_admin,
            full_name=profile.get("full_name"),
        )

    async def register(
        self,
        *,
        username: str,
        password: str,
        full_name: str,
        department: str,
        phone: str,
        role: str,
        is_disabled: bool = False,
    ) -> UserIdentity:
        """Self-service sign-up: the login name is an ID number and the profile is complete."""
        id_number = normalize_id_number(username)
        if id_number is None:
            raise ValueError("username must be an ID number")
        if not (full_name.strip() and department.strip() and phone.strip()):
            raise ValueError("full_name, department and phone are required")
        identity = await self.create_user(
            username=id_number,
            password=password,
            role=role,
            is_disabled=is_disabled,
            full_name=full_name,
            department=department,
            phone=phone,
        )
        await self._audit(actor=identity.user_id, action="auth.register", target=identity.username)
        return identity

    async def list_users(self) -> list[UserInfo]:
        async with self._db.session_factory() as session:
            rows = (
                await session.scalars(
                    # Newest first: a self-registered login name is an ID number, which
                    # is no order to read by, and the newest accounts are the ones to look at.
                    select(User).options(selectinload(User.role)).order_by(User.id.desc())
                )
            ).all()
            return [_info(row) for row in rows]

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
        if role is not None and (not role or len(role) > _USERNAME_MAX):
            raise ValueError("role is required")
        if password is not None and (not password or len(password) > _PASSWORD_MAX):
            raise ValueError("password is required")
        # Hash off the event loop and before the transaction opens.
        password_hash = await self._hash(password) if password is not None else None
        async with self._db.session_factory() as session:
            user = await session.scalar(
                select(User).where(User.user_id == user_id).options(selectinload(User.role))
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
            return _info(user, role=role)

    async def bootstrap_admin(self, *, role: str = "admin") -> UserIdentity | None:
        """Create the first admin when both bootstrap settings are set and the table is empty."""
        username = self._settings.bootstrap_admin_username
        password = self._settings.bootstrap_admin_password
        if not username or not password:
            if username or password:
                logger.warning(
                    "bootstrap admin skipped: set both "
                    "BOOTSTRAP_ADMIN_USERNAME and BOOTSTRAP_ADMIN_PASSWORD"
                )
            return None
        async with self._db.session_factory() as session:
            existing = await session.scalar(select(func.count()).select_from(User))
        if existing:
            return None
        try:
            identity = await self.create_user(
                username=username,
                password=password,
                role=role,
                is_admin=True,
                display_name="Administrator",
            )
        except ValueError:
            logger.info("bootstrap admin skipped: user already exists")
            return None
        logger.info("bootstrapped admin user_id=%s", identity.user_id)
        return identity

    async def _allocate_user_id(self, session, username: str, *, opaque: bool) -> str:
        base = sanitize_user_id(username, max_len=self._max_len, opaque=opaque)
        candidate = base
        for n in range(2, 1000):
            taken = await session.scalar(select(User.id).where(User.user_id == candidate))
            if taken is None:
                return candidate
            candidate = disambiguate_user_id(base, n, max_len=self._max_len)
        raise ValueError("could not allocate user_id")

    async def _audit(
        self,
        *,
        actor: str | None,
        action: str,
        target: str,
        touch_login: bool = False,
    ) -> None:
        # ``detail`` stays empty: it must never receive a password or token.
        async with self._db.session_factory() as session:
            if touch_login and actor is not None:
                user = await session.scalar(select(User).where(User.user_id == actor))
                if user is not None:
                    user.last_login_at = datetime.now(timezone.utc)
            session.add(
                AuditLog(
                    actor_user_id=actor,
                    action=action,
                    target=target[:255],
                    detail=None,
                )
            )
            await session.commit()


def _identity(user: User) -> UserIdentity:
    return UserIdentity(
        user_id=user.user_id,
        username=user.username,
        role=user.role.name,
        is_admin=bool(user.is_admin),
        full_name=user.full_name,
    )


def _info(user: User, *, role: str | None = None) -> UserInfo:
    return UserInfo(
        user_id=user.user_id,
        username=user.username,
        role=role if role is not None else user.role.name,
        is_admin=bool(user.is_admin),
        is_disabled=bool(user.is_disabled),
        created_at=as_utc(user.created_at),
        last_login_at=as_utc(user.last_login_at),
        full_name=user.full_name,
        department=user.department,
        phone=user.phone,
    )
