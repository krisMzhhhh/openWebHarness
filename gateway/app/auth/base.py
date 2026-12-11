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
    # What a page calls this person. ``None`` for an account with no profile (or an
    # SSO provider): the login name is then all there is to show.
    full_name: str | None = None

    @property
    def display_name(self) -> str:
        """The name when the account has one, else the login name."""
        return self.full_name or self.username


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
    # The profile an account was given at sign-up or by an administrator; all ``None``
    # for an account that has none.
    full_name: str | None = None
    department: str | None = None
    phone: str | None = None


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
        """Every account, newest first."""

    @abstractmethod
    async def create_user(
        self,
        *,
        username: str,
        password: str,
        role: str,
        is_admin: bool = False,
        full_name: str | None = None,
        department: str | None = None,
        phone: str | None = None,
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
        full_name: str | None = None,
        department: str | None = None,
        phone: str | None = None,
    ) -> UserInfo | None:
        """Change the given fields of an account; ``None`` when ``user_id`` is unknown.

        A profile field left as ``None`` keeps its value; ``""`` clears it.
        """


class SelfRegistrationProvider(ABC):
    """Optional ``AuthProvider`` extension: self-service sign-up from ``/register``.

    ``routes/auth.py`` offers the page only to a provider that has this, and only
    while ``REGISTRATION_ENABLED`` is on. A provider backed by a company directory
    (SSO, a trusted header) leaves it out, and ``/register`` then answers that
    sign-up is closed.
    """

    @abstractmethod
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
        """Insert an account the visitor created for themselves.

        Raises ``UsernameTakenError`` when the login name is taken and ``ValueError``
        for a field that is missing or too long. ``is_disabled`` is how "wait for an
        administrator" is expressed: a disabled account cannot log in.
        """


def is_dns1123_label(value: str, *, max_len: int = 59) -> bool:
    """True when ``value`` is a single DNS-1123 label within ``max_len``."""
    return 1 <= len(value) <= max_len and _LABEL.fullmatch(value) is not None


# The longest value each profile column holds; the columns are declared to match.
PROFILE_LIMITS = {"full_name": 64, "department": 64, "phone": 32}

# A resident ID number: 17 digits and a check character, which is a digit or ``X``.
ID_NUMBER = re.compile(r"^[0-9]{17}[0-9X]$")


def normalize_id_number(raw: str) -> str | None:
    """The canonical form of ``raw`` when it is shaped like an ID number, else ``None``.

    The check character is upper-cased, so an account is found the same way whether
    the employee typed ``x`` or ``X``.
    """
    value = raw.strip().upper()
    return value if ID_NUMBER.fullmatch(value) else None


def id_number_check_digit_ok(number: str) -> bool:
    """Whether the last character is the one GB 11643-1999 derives from the first 17.

    A format check, not proof of identity: the rule is public, so a made-up number
    can pass it. It catches typos and random input, nothing more.
    """
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    total = sum(int(digit) * weight for digit, weight in zip(number[:17], weights, strict=True))
    return "10X98765432"[total % 11] == number[17]


def sanitize_user_id(raw: str, *, max_len: int = 59, opaque: bool = False) -> str:
    """Map an arbitrary username onto a DNS-1123 label of at most ``max_len``.

    ASCII names slug in place (``Alice.Smith`` → ``alice-smith``). Names with
    no usable characters, or slugs that would exceed ``max_len``, fall back to
    a stable ``u-`` + sha256 prefix so the result still identifies that input.

    ``opaque`` asks for that fallback whatever the name looks like: for a login
    name that must not travel into a URL, a container name or an access log.
    """
    if max_len < 1:
        raise ValueError("max_len must be >= 1")
    slug = "" if opaque else re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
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
