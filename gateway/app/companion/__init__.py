"""Local companion reverse-WSS bridge and dual-verified internal MCP endpoint."""

from app.companion.bridge import (
    COMPANION_OFFLINE_GUIDANCE,
    COMPANION_PANIC_GUIDANCE,
    COMPANION_STOP_GUIDANCE,
    COMPANION_TIMEOUT_GUIDANCE,
    CompanionBridge,
    CompanionOfflineError,
    CompanionPanicError,
    CompanionProtocolError,
    CompanionSession,
    CompanionStoppedError,
    CompanionTimeoutError,
)
from app.companion.service import CompanionService
from app.companion.store import SUPPORTED_PLATFORMS, CompanionDeviceRecord, CompanionStore
from app.companion.tokens import (
    COMPANION_TOKEN_ENV,
    derive_container_token,
    normalize_ip,
    resolve_gateway_secret,
    verify_container_token,
)

__all__ = [
    "COMPANION_OFFLINE_GUIDANCE",
    "COMPANION_PANIC_GUIDANCE",
    "COMPANION_STOP_GUIDANCE",
    "COMPANION_TIMEOUT_GUIDANCE",
    "COMPANION_TOKEN_ENV",
    "CompanionBridge",
    "CompanionDeviceRecord",
    "CompanionOfflineError",
    "CompanionPanicError",
    "CompanionProtocolError",
    "CompanionService",
    "CompanionSession",
    "CompanionStoppedError",
    "CompanionStore",
    "CompanionTimeoutError",
    "SUPPORTED_PLATFORMS",
    "derive_container_token",
    "normalize_ip",
    "resolve_gateway_secret",
    "verify_container_token",
]
