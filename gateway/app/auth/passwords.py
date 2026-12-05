"""Password hashing. Callers must run ``hash`` / ``verify`` via ``asyncio.to_thread``.

``argon2id`` is the default: the offline wheel was measured at about ``60.6 ms``
[实测值]. ``scrypt`` (stdlib, ``n=16384``, about ``112.9 ms`` [实测值]) remains
available for hosts that cannot import ``argon2-cffi``. New hashes use the
configured algorithm; ``verify`` still accepts either encoding.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Protocol


class PasswordHasher(Protocol):
    """Synchronous hasher. Never call this on the event-loop thread."""

    def hash(self, password: str) -> str:
        """Return a stored encoding of ``password``."""

    def verify(self, password: str, hashed: str) -> bool:
        """Constant-time check. Malformed encodings return ``False``."""


class ScryptHasher:
    """stdlib ``hashlib.scrypt``. Parameters match the measured baseline."""

    n = 16384  # 2**14 [实测值]
    r = 8
    p = 1
    dklen = 32

    def hash(self, password: str) -> str:
        salt = os.urandom(16)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=self.n,
            r=self.r,
            p=self.p,
            dklen=self.dklen,
            maxmem=64 * 1024 * 1024,
        )
        return "scrypt${ln}${r}${p}${salt}${dk}".format(
            ln=self.n.bit_length() - 1,
            r=self.r,
            p=self.p,
            salt=_b64(salt),
            dk=_b64(derived),
        )

    def verify(self, password: str, hashed: str) -> bool:
        try:
            kind, ln_s, r_s, p_s, salt_b64, dk_b64 = hashed.split("$")
            if kind != "scrypt":
                return False
            ln, r, p = int(ln_s), int(r_s), int(p_s)
            if not 10 <= ln <= 20 or not 1 <= r <= 32 or not 1 <= p <= 8:
                return False
            salt = _b64decode(salt_b64)
            expected = _b64decode(dk_b64)
            derived = hashlib.scrypt(
                password.encode("utf-8"),
                salt=salt,
                n=1 << ln,
                r=r,
                p=p,
                dklen=len(expected),
                maxmem=64 * 1024 * 1024,
            )
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(derived, expected)


class Argon2Hasher:
    """``argon2-cffi`` PasswordHasher defaults (the measured ``argon2id`` setup)."""

    def __init__(self) -> None:
        try:
            from argon2 import PasswordHasher as _PasswordHasher
            from argon2.exceptions import (
                InvalidHashError,
                VerificationError,
                VerifyMismatchError,
            )
        except ImportError as exc:
            raise RuntimeError(
                "PASSWORD_HASHER=argon2id requires the argon2-cffi package; "
                "install it or set PASSWORD_HASHER=scrypt"
            ) from exc
        self._hasher = _PasswordHasher()
        self._errors = (VerifyMismatchError, VerificationError, InvalidHashError)

    def hash(self, password: str) -> str:
        encoded = self._hasher.hash(password)
        if len(encoded) > 255:
            raise RuntimeError("argon2 hash does not fit the users.password_hash column")
        return encoded

    def verify(self, password: str, hashed: str) -> bool:
        try:
            return bool(self._hasher.verify(hashed, password))
        except self._errors:
            return False


class HashService:
    """Configured primary hasher, plus verify support for both encodings."""

    def __init__(self, name: str) -> None:
        if name == "argon2id":
            self._primary: PasswordHasher = Argon2Hasher()
        elif name == "scrypt":
            self._primary = ScryptHasher()
        else:
            raise ValueError(f"unsupported password hasher: {name}")
        self._scrypt: ScryptHasher | None = None
        self._argon2: Argon2Hasher | None = self._primary if name == "argon2id" else None

    def hash(self, password: str) -> str:
        return self._primary.hash(password)

    def verify(self, password: str, hashed: str) -> bool:
        if hashed.startswith("$argon2"):
            return self._argon2_hasher().verify(password, hashed)
        if hashed.startswith("scrypt$"):
            return self._scrypt_hasher().verify(password, hashed)
        return False

    def _scrypt_hasher(self) -> ScryptHasher:
        if self._scrypt is None:
            self._scrypt = self._primary if isinstance(self._primary, ScryptHasher) else ScryptHasher()
        return self._scrypt

    def _argon2_hasher(self) -> Argon2Hasher:
        if self._argon2 is None:
            self._argon2 = Argon2Hasher()
        return self._argon2


def build_hasher(name: str) -> HashService:
    """Hasher named by ``Settings.password_hasher``."""
    return HashService(name)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)
