"""Per-container virtual LLM token derivation and constant-time verification.

Tokens are derived via HMAC-SHA256 from ``GATEWAY_SECRET`` and the container's
identity ``(user_id, role, source_type, shell_id)``, so they survive gateway
restarts and container sleep/wake without storing secrets in SQLite or
exposing the real upstream LLM key inside user containers (ADR-004).

It lives in ``app.auth``, beside the arithmetic it builds on, because two
packages need it and neither may import the other for it: ``app.runtime``
mints the token into a container's environment, ``app.llm_proxy`` verifies it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.auth.tokens import (
    CONTAINER_TOKEN_PREFIX,
    derive_container_token,
    verify_container_token,
)
from app.config import LLM_TOKEN_ENV

LLM_TOKEN_PREFIX = "owhl_v1."
LLM_TOKEN_PURPOSE = "llm"
VALID_SOURCE_TYPES = frozenset({"user", "template"})

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_SHELL_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")
_SIG_RE = re.compile(r"^[a-f0-9]{64}$")


@dataclass(frozen=True, slots=True)
class LlmTokenClaims:
    """Verified identity claims encoded inside a virtual LLM container token."""

    user_id: str
    role: str
    source_type: str
    shell_id: str


def _validate_claims(
    *,
    user_id: str,
    role: str,
    source_type: str,
    shell_id: str,
) -> None:
    if source_type not in VALID_SOURCE_TYPES:
        raise ValueError(f"invalid source_type: {source_type!r}")
    if not _LABEL_RE.fullmatch(user_id):
        raise ValueError(f"invalid user_id: {user_id!r}")
    if not _LABEL_RE.fullmatch(role):
        raise ValueError(f"invalid role: {role!r}")
    if not _SHELL_ID_RE.fullmatch(shell_id):
        raise ValueError(f"invalid shell_id: {shell_id!r}")


def derive_llm_token(
    secret: bytes,
    *,
    user_id: str,
    role: str,
    source_type: str = "user",
    shell_id: str,
) -> str:
    """Derive a self-describing HMAC-signed virtual LLM token for one container shell."""
    _validate_claims(
        user_id=user_id,
        role=role,
        source_type=source_type,
        shell_id=shell_id,
    )
    raw = derive_container_token(
        secret,
        purpose=LLM_TOKEN_PURPOSE,
        user_id=user_id,
        role=role,
        source_type=source_type,
        shell_id=shell_id,
    )
    sig = raw.removeprefix(CONTAINER_TOKEN_PREFIX)
    return f"{LLM_TOKEN_PREFIX}{source_type}.{user_id}.{role}.{shell_id}.{sig}"


def parse_and_verify_llm_token(secret: bytes, raw_token: str | None) -> LlmTokenClaims | None:
    """Parse and constant-time verify a virtual LLM token; returns ``None`` if invalid."""
    if not raw_token or not raw_token.startswith(LLM_TOKEN_PREFIX):
        return None
    body = raw_token[len(LLM_TOKEN_PREFIX) :]
    parts = body.split(".")
    if len(parts) != 5:
        return None
    source_type, user_id, role, shell_id, sig = parts
    if source_type not in VALID_SOURCE_TYPES:
        return None
    if (
        not _LABEL_RE.fullmatch(user_id)
        or not _LABEL_RE.fullmatch(role)
        or not _SHELL_ID_RE.fullmatch(shell_id)
        or not _SIG_RE.fullmatch(sig)
    ):
        return None
    if not verify_container_token(
        secret,
        token=f"{CONTAINER_TOKEN_PREFIX}{sig}",
        purpose=LLM_TOKEN_PURPOSE,
        user_id=user_id,
        role=role,
        source_type=source_type,
        shell_id=shell_id,
    ):
        return None
    return LlmTokenClaims(
        user_id=user_id,
        role=role,
        source_type=source_type,
        shell_id=shell_id,
    )
