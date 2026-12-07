"""Companion pairing tokens (stored only as SHA-256), plus the gateway-secret helpers it shares.

The secret and the derived container tokens live in ``app.auth.tokens`` so that the runtime and
the next internal endpoint (ADR-004 decision 1) do not import the companion feature for them.
"""

from __future__ import annotations

import hashlib
import ipaddress
import secrets

from app.auth.tokens import (
    CONTAINER_TOKEN_PREFIX,
    derive_container_token,
    resolve_gateway_secret,
    verify_container_token,
)

__all__ = [
    "COMPANION_TOKEN_ENV",
    "CONTAINER_TOKEN_PREFIX",
    "PAIRING_TOKEN_PREFIX",
    "derive_container_token",
    "generate_pairing_token",
    "hash_pairing_token",
    "normalize_ip",
    "resolve_gateway_secret",
    "verify_container_token",
]

COMPANION_TOKEN_ENV = "OPENHARNESS_COMPANION_TOKEN"
PAIRING_TOKEN_PREFIX = "owhc_"

def generate_pairing_token() -> str:
    """Generate a high-entropy pairing token stored only as SHA-256 hash."""
    return f"{PAIRING_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def hash_pairing_token(raw_token: str) -> str:
    """Hash a raw pairing token with SHA-256 hex digest."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def normalize_ip(raw: str | None) -> str | None:
    """Normalize an IPv4/IPv6 string, unwrapping IPv4-mapped IPv6 addresses."""
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)
