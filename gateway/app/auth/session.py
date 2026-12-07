"""Opaque server-side sessions and the same-origin guard.

The cookie holds 32 random bytes (``token_urlsafe(32)``). The principal and
the expiry stay in this process — phase 1 runs one worker, so an in-memory
store matches the single-worker rule. ``COOKIE_SECURE`` selects the
``__Host-`` cookie name; the cookie never sets ``Domain``.

``same_origin`` compares ``Origin`` (else ``Referer``) with ``Host``. Writes
and WebSocket upgrades that fail the check are rejected with ``403`` before
any credential work.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CROSS_ORIGIN = {"detail": "cross-origin request rejected"}
_CROSS_ORIGIN_BODY = json.dumps(_CROSS_ORIGIN).encode("utf-8")


class SessionStore:
    """In-memory session table keyed by the cookie token."""

    def __init__(
        self,
        ttl: timedelta,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if ttl <= timedelta(0):
            raise ValueError("session ttl must be positive")
        self._ttl = ttl
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._items: dict[str, tuple[str, datetime]] = {}

    @classmethod
    def from_settings(cls, settings: Settings) -> SessionStore:
        return cls(timedelta(days=settings.session_ttl_days))

    def issue(self, user_id: str) -> str:
        self._purge_expired()
        token = secrets.token_urlsafe(32)
        self._items[token] = (user_id, self._clock() + self._ttl)
        return token

    def get_user_id(self, token: str | None) -> str | None:
        if not token:
            return None
        self._purge_expired()
        item = self._items.get(token)
        if item is None:
            return None
        user_id, _expires_at = item
        return user_id

    def _purge_expired(self) -> None:
        now = self._clock()
        expired = [token for token, (_user_id, expires_at) in self._items.items() if expires_at <= now]
        for token in expired:
            self._items.pop(token, None)

    def revoke(self, token: str | None) -> None:
        if token:
            self._items.pop(token, None)

    def revoke_user(self, user_id: str, *, keep_token: str | None = None) -> int:
        """Revoke every session belonging to ``user_id`` (optionally sparing ``keep_token``)."""
        targets = [
            token
            for token, (owner, _expires_at) in self._items.items()
            if owner == user_id and token != keep_token
        ]
        for token in targets:
            self._items.pop(token, None)
        return len(targets)


def attach_session_cookie(response: Response, settings: Settings, token: str) -> None:
    """Set the session cookie. ``__Host-`` cookies are ``Secure`` + ``Path=/`` and have no ``Domain``."""
    response.set_cookie(
        key=settings.effective_cookie_name,
        value=token,
        max_age=settings.session_ttl_days * 24 * 60 * 60,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=settings.effective_cookie_name,
        path="/",
        secure=settings.cookie_secure,
        httponly=True,
        samesite="lax",
    )


def same_origin(host: str | None, origin: str | None, referer: str | None = None) -> bool:
    """True when ``Origin`` (or, if absent, ``Referer``) names the same host as ``Host``.

    A present ``Origin`` is authoritative, including the literal ``null``.
    Missing both headers fails closed.
    """
    if not host:
        return False
    if origin:
        return _host_matches(host, origin)
    if referer:
        return _host_matches(host, referer)
    return False


def _host_matches(host_header: str, url: str) -> bool:
    if url == "null":
        return False
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return False
    host_name, host_port = _split_host(host_header)
    if host_name != parts.hostname.lower():
        return False
    # urlsplit rejects ports outside 0–65535 (and non-numeric ports) with ValueError.
    # A malformed Origin/Referer is a failed check, not a server error.
    try:
        origin_port = parts.port
    except ValueError:
        return False
    if not _valid_port(host_port) or not _valid_port(origin_port):
        return False
    default = 443 if parts.scheme == "https" else 80
    return (host_port if host_port is not None else default) == (
        origin_port if origin_port is not None else default
    )


def _valid_port(port: int | None) -> bool:
    """``None`` means “use the scheme default”. Any other value must be 1–65535."""
    return port is None or 1 <= port <= 65535


def _split_host(value: str) -> tuple[str, int | None]:
    value = value.strip().lower()
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return value, None
        name = value[1:end]
        rest = value[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return name, int(rest[1:])
        return name, None
    if value.count(":") == 1:
        name, port = value.rsplit(":", 1)
        if port.isdigit():
            return name, int(port)
    return value, None


def _headers(scope: Scope, name: str) -> list[str]:
    target = name.lower().encode("latin-1")
    return [
        value.decode("latin-1")
        for key, value in scope.get("headers", [])
        if key.lower() == target
    ]


class SameOriginMiddleware:
    """Reject cross-site writes and WebSocket upgrades with HTTP ``403``.

    This is raw ASGI middleware: ``BaseHTTPMiddleware`` buffers bodies and does
    not see WebSocket scopes cleanly. ``lifespan`` and safe methods pass through.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        path = scope.get("path", "")
        if kind == "http" and scope.get("method", "").upper() in _WRITE_METHODS:
            if not _is_exempt_internal_http_path(path) and not _scope_same_origin(scope):
                response = JSONResponse({"detail": "cross-origin request rejected"}, status_code=403)
                await response(scope, receive, send)
                return
        elif kind == "websocket":
            if path != "/api/companion/ws" and not _scope_same_origin(scope):
                await _deny_websocket(send)
                return
        await self.app(scope, receive, send)


def _is_exempt_internal_http_path(path: str) -> bool:
    """Exempt container-to-gateway ``/internal/`` calls (auth is token + source IP)."""
    if not path.startswith("/internal/"):
        return False
    if "\\" in path:
        return False
    return ".." not in path.split("/")


def _scope_same_origin(scope: Scope) -> bool:
    """Every Origin must match. A request with no Origin falls back to Referer."""
    hosts = _headers(scope, "host")
    host = hosts[0] if hosts else None
    origins = _headers(scope, "origin")
    if origins:
        return all(same_origin(host, origin) for origin in origins)
    referers = _headers(scope, "referer")
    return same_origin(host, None, referers[0] if referers else None)


async def _deny_websocket(send: Send) -> None:
    """HTTP ``403`` on the upgrade, before ``websocket.accept``."""
    await send(
        {
            "type": "websocket.http.response.start",
            "status": 403,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send(
        {
            "type": "websocket.http.response.body",
            "body": _CROSS_ORIGIN_BODY,
            "more_body": False,
        }
    )
