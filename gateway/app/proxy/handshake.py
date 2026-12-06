"""Server-side launch-token handshake and ``dsh-auth-*`` cookie cache.

The gateway extracts the latest launch token from container logs, exchanges it
with DSH over ``GET /?token=...`` (without following redirects), and caches the
resulting ``dsh-auth-*`` cookies per ``(user_id, dial_authority, authority_host, proto)``.

Neither the launch token nor the upstream ``dsh-auth-*`` cookies ever leave the
gateway or appear in logs or exception messages.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from urllib.parse import quote

import httpx

from app.runtime.base import Endpoint, RuntimeBackend
from app.runtime.token_extractor import extract_launch_token

TOKEN_RETRY_ATTEMPTS = 6
TOKEN_RETRY_DELAY_SECONDS = 0.25
REHANDSHAKE_COOLDOWN_SECONDS = 2.0

_CacheKey = tuple[str, str, str, str]
_in_token_exchange = ContextVar("in_dsh_token_exchange", default=False)


def _outside_token_exchange(_record: logging.LogRecord) -> bool:
    return not _in_token_exchange.get()


# HTTPX logs request URLs at INFO. HTTPCore can log response headers at DEBUG.
# Filter only while this task is exchanging a token, leaving other requests visible.
for _name in ("httpx", "httpcore.http11", "httpcore.http2"):
    logging.getLogger(_name).addFilter(_outside_token_exchange)


class HandshakeError(Exception):
    """Upstream DSH launch-token exchange failed. Never carries tokens or cookies."""


def extract_dsh_auth_cookie(set_cookie_headers: Iterable[str]) -> str:
    """Extract ``dsh-auth-*`` name=value pairs from upstream ``Set-Cookie`` headers."""
    pairs: list[str] = []
    for header in set_cookie_headers:
        first = header.split(";", 1)[0]
        name, sep, value = first.partition("=")
        if not sep:
            continue
        clean_name = name.strip()
        clean_value = value.strip()
        if clean_name.lower().startswith("dsh-auth-") and clean_value:
            pairs.append(f"{clean_name}={clean_value}")
    return "; ".join(pairs)


class HandshakeManager:
    """Coalesced per-authority handshake cache for HTTP and WebSocket channels."""

    def __init__(
        self,
        runtime: RuntimeBackend,
        client: httpx.AsyncClient,
        *,
        token_retry_attempts: int = TOKEN_RETRY_ATTEMPTS,
        token_retry_delay: float = TOKEN_RETRY_DELAY_SECONDS,
        rehandshake_cooldown_seconds: float = REHANDSHAKE_COOLDOWN_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if token_retry_attempts < 1:
            raise ValueError("token_retry_attempts must be >= 1")
        if token_retry_delay < 0:
            raise ValueError("token_retry_delay must be >= 0")
        if rehandshake_cooldown_seconds < 0:
            raise ValueError("rehandshake_cooldown_seconds must be >= 0")
        self._runtime = runtime
        self._client = client
        self._token_retry_attempts = token_retry_attempts
        self._token_retry_delay = token_retry_delay
        self._rehandshake_cooldown = rehandshake_cooldown_seconds
        self._clock = clock or time.monotonic
        self._cache: dict[_CacheKey, str] = {}
        self._locks: dict[_CacheKey, asyncio.Lock] = {}
        self._cooldown_until: dict[_CacheKey, float] = {}

    def is_in_cooldown(
        self,
        user_id: str,
        dial_authority: str,
        authority_host: str,
        proto: str,
        rejected_cookie: str,
    ) -> bool:
        """True when a repeat 401 for ``rejected_cookie`` is still within cooldown."""
        if self._rehandshake_cooldown <= 0:
            return False
        key: _CacheKey = (user_id, dial_authority, authority_host, proto)
        if self._cache.get(key) != rejected_cookie:
            return False
        until = self._cooldown_until.get(key)
        if until is None:
            return False
        if self._clock() < until:
            return True
        self._cooldown_until.pop(key, None)
        return False

    async def get_cookie(
        self,
        user_id: str,
        endpoint: Endpoint,
        authority_host: str,
        proto: str,
        *,
        stale_cookie: str | None = None,
    ) -> str:
        """Return cached ``dsh-auth-*`` cookies or perform a fresh handshake."""
        key: _CacheKey = (user_id, endpoint.authority, authority_host, proto)
        cached = self._cache.get(key)
        if cached is not None and cached != stale_cookie:
            return cached

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(key)
            if cached is not None and cached != stale_cookie:
                return cached
            if stale_cookie is not None and cached == stale_cookie:
                if self._rehandshake_cooldown > 0 and self._clock() < self._cooldown_until.get(
                    key, 0.0
                ):
                    return cached
                self._cache.pop(key, None)

            token = await self._poll_launch_token(user_id)
            handshake_url = f"{endpoint.base_url}/?token={quote(token, safe='')}"
            log_context = _in_token_exchange.set(True)
            try:
                response = await self._client.get(
                    handshake_url,
                    headers={
                        "Host": authority_host,
                        "X-Forwarded-Host": authority_host,
                        "X-Forwarded-Proto": proto,
                    },
                    follow_redirects=False,
                )
            except httpx.HTTPError:
                self._runtime.invalidate_ready(user_id)
                # Suppress httpx exception chain because it carries the launch-token URL.
                raise HandshakeError("upstream handshake request failed") from None
            finally:
                _in_token_exchange.reset(log_context)

            cookie = extract_dsh_auth_cookie(response.headers.get_list("set-cookie"))
            if not cookie:
                raise HandshakeError("upstream did not issue dsh-auth cookie")
            self._cache[key] = cookie
            if stale_cookie is not None and cookie == stale_cookie and self._rehandshake_cooldown > 0:
                self._cooldown_until[key] = self._clock() + self._rehandshake_cooldown
            else:
                self._cooldown_until.pop(key, None)
            return cookie

    async def _poll_launch_token(self, user_id: str) -> str:
        for attempt in range(self._token_retry_attempts):
            logs = await self._runtime.read_tail_logs(user_id)
            token = extract_launch_token(logs)
            if token is not None:
                return token
            if attempt + 1 < self._token_retry_attempts and self._token_retry_delay > 0:
                await asyncio.sleep(self._token_retry_delay)
        raise HandshakeError("launch token not available")

    def invalidate(self, user_id: str) -> None:
        """Drop every cached cookie for ``user_id`` (e.g. on container stop/restart)."""
        for key in [k for k in self._cache if k[0] == user_id]:
            self._cache.pop(key, None)
        for key in [k for k in self._cooldown_until if k[0] == user_id]:
            self._cooldown_until.pop(key, None)

    def invalidate_entry(
        self, user_id: str, dial_authority: str, authority_host: str, proto: str
    ) -> None:
        """Drop a single cached cookie entry."""
        key: _CacheKey = (user_id, dial_authority, authority_host, proto)
        self._cache.pop(key, None)
        self._cooldown_until.pop(key, None)

    def invalidate_runtime_ready(self, user_id: str) -> None:
        """Drop any cached runtime readiness entry for ``user_id``."""
        self._runtime.invalidate_ready(user_id)
