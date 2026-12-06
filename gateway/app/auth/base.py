"""AuthProvider slot: the only identity type routes and the proxy may see.

Upper layers receive ``UserIdentity`` and never touch the ``User`` table.
``user_id`` is a DNS-1123 label so it can be used in ``/u/<user>/`` and in
container names. The length cap is ``59`` [上游锁定值], matching
``MAX_USER_LEN = 63 - len("dsh-")``.
"""

from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")


@dataclass(frozen=True, slots=True)
class UserIdentity:
    """Normalized principal. No password hash, no row ids."""

    user_id: str
    username: str
    role: str
    is_admin: bool


class AuthProvider(ABC):
    """Authentication slot. Phase 1 uses ``LocalDBAuth``; SSO swaps this."""

    @abstractmethod
    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        """Return the principal, or ``None`` when credentials are rejected.

        Implementations must not raise different errors for a missing account
        and a wrong password — callers map ``None`` to one ``401``.
        """

    @abstractmethod
    async def get_identity(self, user_id: str) -> UserIdentity | None:
        """Resolve a session's ``user_id`` to a current principal."""


@dataclass(frozen=True, slots=True)
class UserInfo:
    """An account as the admin API lists it. No password hash, no row ids."""

    user_id: str
    username: str
    role: str
    is_admin: bool
    is_disabled: bool
    created_at: datetime | None = None
    last_login_at: datetime | None = None


class UsernameTakenError(ValueError):
    """``create_user`` was asked for a username that already exists."""


class UserAdminProvider(ABC):
    """Optional ``AuthProvider`` extension: local account administration.

    ``routes/admin.py`` manages accounts through this slot only. A provider
    backed by a company directory (SSO, a trusted header) leaves it out, and
    the account endpoints then answer ``404``.
    """

    @abstractmethod
    async def list_users(self) -> list[UserInfo]:
        """Every account, ordered by username."""

    @abstractmethod
    async def create_user(
        self, *, username: str, password: str, role: str, is_admin: bool = False
    ) -> UserIdentity:
        """Insert an account. Raises ``UsernameTakenError`` when the name is taken."""

    @abstractmethod
    async def update_user(
        self,
        user_id: str,
        *,
        role: str | None = None,
        is_admin: bool | None = None,
        is_disabled: bool | None = None,
        password: str | None = None,
    ) -> UserInfo | None:
        """Change the given fields of an account; ``None`` when ``user_id`` is unknown."""


def is_dns1123_label(value: str, *, max_len: int = 59) -> bool:
    """True when ``value`` is a single DNS-1123 label within ``max_len``."""
    return 1 <= len(value) <= max_len and _LABEL.fullmatch(value) is not None


def sanitize_user_id(raw: str, *, max_len: int = 59) -> str:
    """Map an arbitrary username onto a DNS-1123 label of at most ``max_len``.

    ASCII names slug in place (``Alice.Smith`` → ``alice-smith``). Names with
    no usable characters, or slugs that would exceed ``max_len``, fall back to
    a stable ``u-`` + sha256 prefix so the result still identifies that input.
    """
    if max_len < 1:
        raise ValueError("max_len must be >= 1")
    slug = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    if not slug:
        slug = "u-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    if len(slug) > max_len:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        keep = max_len - len(digest) - 1
        if keep < 1:
            slug = digest[:max_len]
        else:
            slug = f"{slug[:keep].rstrip('-')}-{digest}"
    slug = slug.strip("-")
    if not is_dns1123_label(slug, max_len=max_len):
        slug = ("u" + hashlib.sha256(raw.encode("utf-8")).hexdigest())[:max_len]
    if not is_dns1123_label(slug, max_len=max_len):
        raise ValueError("cannot derive a DNS-1123 user_id")
    return slug


def disambiguate_user_id(base: str, n: int, *, max_len: int = 59) -> str:
    """Append ``-n`` to a taken label without exceeding ``max_len``."""
    if n < 2:
        raise ValueError("disambiguator must be >= 2")
    suffix = f"-{n}"
    keep = max_len - len(suffix)
    if keep < 1:
        raise ValueError("max_len is too small to disambiguate a user_id")
    head = base[:keep].rstrip("-")
    if not head or not head[:1].isalnum():
        head = "u"
    candidate = f"{head}{suffix}"
    if not is_dns1123_label(candidate, max_len=max_len):
        raise ValueError("disambiguated user_id is not a DNS-1123 label")
    return candidate
