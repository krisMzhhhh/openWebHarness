"""Gateway-secret derivation: where the secret comes from and the HMAC tokens drawn from it.

Tokens are derived on demand from the gateway secret and a container's identity,
never stored, so they survive a gateway restart and a container's wake-up alike
(ADR-004 decision 1). Each feature names its own ``purpose`` and keeps its own
prefix and environment variable; this module only holds the arithmetic.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

from app.config import Settings

CONTAINER_TOKEN_PREFIX = "owht_"
_SECRET_FILENAME = ".gateway_secret"


def resolve_gateway_secret(settings: Settings) -> bytes:
    """Return the gateway HMAC secret from ``GATEWAY_SECRET`` or ``<data_dir>/.gateway_secret``."""
    if settings.gateway_secret is not None:
        return settings.gateway_secret.encode("utf-8")
    return _load_or_create_secret(settings.data_dir / _SECRET_FILENAME)


def resolve_identity_secret(settings: Settings) -> bytes:
    """Keep account encryption independent of gateway token rotation."""
    return _load_or_create_secret(settings.data_dir / ".identity_secret")


def _load_or_create_secret(secret_path: Path) -> bytes:
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_secret_file(secret_path)
    if existing is not None:
        return existing

    generated = secrets.token_hex(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(secret_path, flags, 0o600)
    except FileExistsError:
        existing = _read_secret_file(secret_path)
        if existing is not None:
            return existing
        raise
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(generated + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return generated.encode("utf-8")


def _read_secret_file(path: Path) -> bytes | None:
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8").strip()
    if len(raw) < 16:
        raise ValueError(f"persisted gateway secret in {path} is too short")
    return raw.encode("utf-8")


def derive_container_token(
    secret: bytes,
    *,
    purpose: str,
    user_id: str,
    role: str,
    source_type: str,
    shell_id: str,
) -> str:
    """Derive a per-container HMAC token that survives gateway restarts without DB state."""
    payload = f"v1|{purpose}|{user_id}|{role}|{source_type}|{shell_id}".encode("utf-8")
    digest = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    return f"{CONTAINER_TOKEN_PREFIX}{digest}"


def verify_container_token(
    secret: bytes,
    *,
    token: str,
    purpose: str,
    user_id: str,
    role: str,
    source_type: str,
    shell_id: str,
) -> bool:
    """Constant-time check for a derived per-container token."""
    if not token or not token.startswith(CONTAINER_TOKEN_PREFIX):
        return False
    expected = derive_container_token(
        secret,
        purpose=purpose,
        user_id=user_id,
        role=role,
        source_type=source_type,
        shell_id=shell_id,
    )
    return hmac.compare_digest(token, expected)


def extract_bearer(raw_header: str | None) -> str | None:
    """Extract the token from an ``Authorization: Bearer <token>`` header."""
    if not raw_header:
        return None
    parts = raw_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None
