"""Phase-2 placeholder: trust a header injected by an authenticating reverse proxy.

Not wired in phase 1. See ``docs/wiki/layers/99-三期选装模块路由.md``.
"""

from __future__ import annotations

from app.auth.base import AuthProvider, UserIdentity


class ProxyHeaderAuth(AuthProvider):
    """Reserved adapter. Phase 1 always uses ``LocalDBAuth``."""

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        raise NotImplementedError("ProxyHeaderAuth is a phase-2 adapter")

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        raise NotImplementedError("ProxyHeaderAuth is a phase-2 adapter")
