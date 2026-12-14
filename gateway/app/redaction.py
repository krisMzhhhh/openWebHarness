"""Credential and secret scrubbing for logs and diagnostic output.

Bottom-layer utility (standard library only) so ``runtime``, ``routes``, and
``main`` can share one redaction implementation without dependency cycles.
"""

from __future__ import annotations

import re

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(token|password|secret|api_key)=([^\s&;,\"']+)"), r"\1=[REDACTED]"),
    (
        re.compile(
            r'(?i)("(?:token|password|secret|api_key|authorization|cookie|set-cookie)"\s*:\s*")([^"]+)(")'
        ),
        r"\1[REDACTED]\3",
    ),
    (re.compile(r"(?i)(dsh-auth-[a-z0-9_-]*)=([^\s;,\"']+)"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)((?:__Host-)?openharness_session)=([^\s;,\"']+)"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._~+/=-]+)"), r"\1[REDACTED]"),
    (re.compile(r"\b(owhc_[A-Za-z0-9._~+/-]+)\b"), "[REDACTED]"),
    (re.compile(r"\b(owht_[A-Za-z0-9._~+/-]+)\b"), "[REDACTED]"),
    (re.compile(r"\b(owhl_[A-Za-z0-9._~+/-]+)\b"), "[REDACTED]"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{6,})\b"), "[REDACTED]"),
)


def redact_secrets(text: str) -> str:
    """Scrub tokens, session cookies, and API keys before emitting log lines."""
    masked = text
    for pattern, repl in _SECRET_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked
