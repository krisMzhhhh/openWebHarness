"""High-level companion slot coordinating store, reverse-WSS bridge, and dual auth."""

from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary

from app.companion.activation import ActivationStore
from app.companion.bridge import CompanionBridge
from app.companion.store import CompanionDeviceRecord, CompanionStore
from app.companion.tokens import (
    COMPANION_TOKEN_ENV,
    normalize_ip,
    verify_container_token,
)
from app.config import Settings
from app.presets.schemas import DEFAULT_MCP_STARTUP_TIMEOUT_MS, CompanionMcpSpec
from app.runtime.base import RuntimeBackend


class CompanionService:
    """Gateway slot injected as ``app.state.companion``."""

    def __init__(
        self,
        settings: Settings,
        store: CompanionStore | None,
        bridge: CompanionBridge,
        gateway_secret: bytes,
    ) -> None:
        self._settings = settings
        self._store = store
        self._bridge = bridge
        self._secret = gateway_secret
        self.activations = ActivationStore()
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def pairing_lock(self, user_id: str) -> asyncio.Lock:
        return self._locks.setdefault(user_id, asyncio.Lock())

    @property
    def slots(self) -> tuple[str, ...]:
        return self._settings.companion_slots

    @property
    def bridge(self) -> CompanionBridge:
        return self._bridge

    @property
    def gateway_secret(self) -> bytes:
        return self._secret

    def attach_store(self, store: CompanionStore) -> None:
        self._store = store

    def _require_store(self) -> CompanionStore:
        if self._store is None:
            raise RuntimeError("companion store not initialized")
        return self._store

    async def issue_pairing(
        self,
        user_id: str,
        *,
        platform: str = "windows",
        device_name: str = "",
    ) -> tuple[str, CompanionDeviceRecord]:
        async with self.pairing_lock(user_id):
            self.activations.cancel(user_id)
            store = self._require_store()
            raw_token, record = await store.issue_pairing(
                user_id, platform=platform, device_name=device_name
            )
            await self._bridge.kick(user_id, code=4002, reason="pairing rotated")
            return raw_token, record

    async def revoke_pairing(self, user_id: str) -> bool:
        async with self.pairing_lock(user_id):
            self.activations.cancel(user_id)
            revoked = await self._require_store().revoke_active(user_id)
            await self._bridge.kick(user_id, code=4002, reason="pairing revoked")
            return revoked

    async def get_status(self, user_id: str) -> dict[str, object]:
        device = await self._require_store().get_active_device(user_id)
        online = self._bridge.is_online(user_id)
        slots = list(self._bridge.online_slots(user_id))
        return {
            "paired": device is not None,
            "online": online,
            "slots": slots,
            "configured_slots": list(self._settings.companion_slots),
            "ws_path": "/api/companion/ws",
            "device": (
                {
                    "id": device.id,
                    "device_name": device.device_name,
                    "platform": device.platform,
                    "created_at": device.created_at.isoformat(),
                    "last_seen_at": (
                        device.last_seen_at.isoformat() if device.last_seen_at else None
                    ),
                }
                if device is not None
                else None
            ),
        }

    async def verify_pairing_token(self, raw_token: str | None) -> CompanionDeviceRecord | None:
        return await self._require_store().verify_pairing_token(raw_token)

    async def touch_device(
        self,
        device_id: int,
        *,
        platform: str | None = None,
        device_name: str | None = None,
    ) -> None:
        await self._require_store().touch_device(
            device_id, platform=platform, device_name=device_name
        )

    def allowed_slots(self, user_id: str) -> tuple[str, ...]:
        """Slots accepted on ``/internal/mcp/companion/{user_id}/{slot}``."""
        return tuple(
            dict.fromkeys(
                (
                    *self._settings.companion_slots,
                    *self._bridge.known_slots(user_id),
                    *self._bridge.online_slots(user_id),
                )
            )
        )

    async def container_mcp_specs(self, user_id: str) -> list[CompanionMcpSpec]:
        """Return per-user companion MCP rows (built-in slots union live online slots)."""
        effective_slots = tuple(
            dict.fromkeys((*self._settings.companion_slots, *self._bridge.online_slots(user_id)))
        )
        if not effective_slots:
            return []
        if not await self._require_store().has_active_device(user_id):
            return []
        base = self._settings.internal_gateway_url
        return [
            CompanionMcpSpec(
                slot=slot,
                url=f"{base}/internal/mcp/companion/{user_id}/{slot}",
                token_env=COMPANION_TOKEN_ENV,
                startup_timeout_ms=DEFAULT_MCP_STARTUP_TIMEOUT_MS,
            )
            for slot in effective_slots
        ]

    async def verify_internal_request(
        self,
        user_id: str,
        *,
        source_ip: str | None,
        bearer_token: str | None,
        runtime: RuntimeBackend | None,
    ) -> tuple[bool, int, str]:
        """Dual-verify container source IP + derived per-container token + active pairing."""
        if runtime is None:
            return (False, 503, "runtime unavailable")
        if not bearer_token:
            return (False, 403, "forbidden: bad or missing companion token")
        client_ip = normalize_ip(source_ip)
        if client_ip is None:
            return (False, 403, "forbidden: missing or invalid source ip")

        identity = await runtime.get_container_identity(user_id)
        if identity is None:
            return (False, 403, "forbidden: no running container for user")
        container_ip = normalize_ip(identity.ip_address)
        if container_ip is None or container_ip != client_ip:
            return (False, 403, "forbidden: source ip mismatch")
        if not identity.role or not identity.shell_id:
            return (False, 403, "forbidden: container identity incomplete")

        if not verify_container_token(
            self._secret,
            token=bearer_token,
            purpose="companion",
            user_id=user_id,
            role=identity.role,
            source_type=identity.source_type,
            shell_id=identity.shell_id,
        ):
            return (False, 403, "forbidden: bad or missing companion token")

        if not await self._require_store().has_active_device(user_id):
            return (False, 403, "forbidden: companion not paired")

        return (True, 200, "ok")

    async def stop_active_tasks(self, user_id: str, *, reason: str = "web_stop") -> bool:
        """Forward a web Stop action to ``user_id``'s connected companion."""
        return await self._bridge.stop_user(user_id, reason=reason)

    async def aclose(self) -> None:
        await self._bridge.aclose()
