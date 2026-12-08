"""Reverse-WSS session registry and MCP ``streamable-http`` JSON-RPC bridge."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.companion.store import SUPPORTED_PLATFORMS

logger = logging.getLogger(__name__)

COMPANION_OFFLINE_GUIDANCE = (
    "Error: 本地伴侣未连接：请先在您的电脑上启动 OpenWebHarness 伴侣并完成配对，然后重试。"
)
COMPANION_PANIC_GUIDANCE = (
    "Error: 本地伴侣已触发紧急停止（Panic Stop），当前操作已中止。"
)
COMPANION_STOP_GUIDANCE = (
    "Error: 网页端已停止当前任务，本地伴侣正在终止执行中的子进程。"
)
COMPANION_TIMEOUT_GUIDANCE = (
    "Error: 本地伴侣调用超时或已断开连接，请检查伴侣状态后重试。"
)
COMPANION_SLOT_DISABLED_GUIDANCE = (
    "Error: 本地伴侣在线，但没有启用这项能力（槽位 {slot}）。请在 companion.config.json 的"
    " mcpServers 中启用 {slot}（或去掉 --no-browser / 在 --slots 里加上 {slot}）并重启伴侣，再重启一次工作空间。"
)

MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_PENDING_RPCS_PER_USER = 16
MAX_SLOTS_PER_USER = 16
SLOT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PROTOCOL_VERSION_DEFAULT = "2025-11-25"


class CompanionOfflineError(RuntimeError):
    """Raised when no active companion WSS session can serve the requested slot."""


class CompanionSlotUnavailableError(CompanionOfflineError):
    """The companion is online but was not started with this slot."""


class CompanionTimeoutError(RuntimeError):
    """Raised when an in-flight RPC times out or loses its WSS peer."""


class CompanionPanicError(RuntimeError):
    """Raised when the companion triggers Panic Stop during an RPC."""


class CompanionStoppedError(RuntimeError):
    """Raised when a web Stop request cancels in-flight companion RPCs."""


class CompanionProtocolError(ValueError):
    """Raised on malformed WS control frames or unsupported platforms."""


@dataclass(slots=True)
class CompanionSession:
    """One active reverse-WSS connection for a paired user."""

    user_id: str
    device_id: int
    platform: str
    device_name: str
    slots: frozenset[str]
    send_text: Callable[[str], Awaitable[None]]
    close: Callable[[int, str], Awaitable[None]]
    connected_at: float
    last_seen_monotonic: float
    panicked: bool = False
    pending: dict[int, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)


class CompanionBridge:
    """Single-worker in-memory registry mapping ``user_id`` to reverse-WSS peer."""

    def __init__(
        self,
        *,
        heartbeat_interval_sec: float = 25.0,
        heartbeat_timeout_sec: float = 65.0,
        rpc_timeout_sec: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if heartbeat_interval_sec <= 0 or heartbeat_timeout_sec <= heartbeat_interval_sec:
            raise ValueError("heartbeat_timeout_sec must exceed heartbeat_interval_sec > 0")
        if rpc_timeout_sec <= 0:
            raise ValueError("rpc_timeout_sec must be > 0")
        self._heartbeat_interval_sec = heartbeat_interval_sec
        self._heartbeat_timeout_sec = heartbeat_timeout_sec
        self._rpc_timeout_sec = rpc_timeout_sec
        self._clock = clock or time.monotonic
        self._sessions: dict[str, CompanionSession] = {}
        self._known_slots: dict[str, set[str]] = {}
        self._tool_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._next_id = 0

    @property
    def heartbeat_interval_sec(self) -> float:
        return self._heartbeat_interval_sec

    @property
    def heartbeat_timeout_sec(self) -> float:
        return self._heartbeat_timeout_sec

    def is_online(self, user_id: str) -> bool:
        session = self._sessions.get(user_id)
        return session is not None and not session.panicked

    def get_session(self, user_id: str) -> CompanionSession | None:
        return self._sessions.get(user_id)

    def online_slots(self, user_id: str) -> tuple[str, ...]:
        session = self._sessions.get(user_id)
        if session is None or session.panicked:
            return ()
        return tuple(sorted(session.slots))

    def known_slots(self, user_id: str) -> tuple[str, ...]:
        return tuple(sorted(self._known_slots.get(user_id, ())))

    def cached_tools(self, user_id: str, slot: str) -> list[str]:
        return [str(t.get("name", "")) for t in self._tool_cache.get((user_id, slot), ())]

    async def register(self, session: CompanionSession) -> None:
        """Bind ``session`` as the sole active companion connection for its user."""
        previous = self._sessions.get(session.user_id)
        self._sessions[session.user_id] = session
        if session.slots:
            self._known_slots.setdefault(session.user_id, set()).update(session.slots)
        if previous is not None and previous is not session:
            self._fail_pending(
                previous, CompanionOfflineError("replaced by newer companion connection")
            )
            try:
                await previous.close(4000, "replaced by new companion connection")
            except Exception:  # noqa: BLE001 — best-effort close of superseded socket
                pass

    def unregister(self, user_id: str, session: CompanionSession) -> None:
        """Remove ``session`` only if it is still the registered active peer."""
        current = self._sessions.get(user_id)
        if current is session:
            del self._sessions[user_id]
        self._fail_pending(session, CompanionOfflineError("companion disconnected"))

    async def kick(self, user_id: str, *, code: int = 4002, reason: str = "pairing revoked") -> None:
        """Disconnect any active companion for ``user_id`` and drop cached tools."""
        session = self._sessions.pop(user_id, None)
        self._known_slots.pop(user_id, None)
        for key in [k for k in self._tool_cache if k[0] == user_id]:
            del self._tool_cache[key]
        if session is None:
            return
        self._fail_pending(session, CompanionOfflineError(reason))
        try:
            await session.close(code, reason)
        except Exception:  # noqa: BLE001
            pass

    def mark_seen(self, session: CompanionSession) -> None:
        session.last_seen_monotonic = self._clock()

    async def handle_client_message(self, session: CompanionSession, raw_text: str) -> None:
        """Process one JSON control/RPC frame received from a connected companion."""
        if len(raw_text.encode("utf-8")) > MAX_WS_MESSAGE_BYTES:
            raise CompanionProtocolError("websocket frame exceeds 16 MiB limit")
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise CompanionProtocolError("malformed JSON frame") from exc
        if not isinstance(payload, dict):
            raise CompanionProtocolError("frame must be a JSON object")

        self.mark_seen(session)
        kind = payload.get("type")

        if kind == "hello":
            platform = str(payload.get("platform", "")).strip().lower()
            if platform not in SUPPORTED_PLATFORMS:
                raise CompanionProtocolError(f"unsupported platform: {platform!r}")
            raw_slots = payload.get("slots")
            if raw_slots is None:
                slots: frozenset[str] = frozenset({"fs"})
            elif isinstance(raw_slots, list) and all(
                isinstance(s, str) and bool(SLOT_NAME_RE.fullmatch(s)) for s in raw_slots
            ):
                slots = frozenset(raw_slots)
                if len(slots) > MAX_SLOTS_PER_USER:
                    raise CompanionProtocolError(
                        f"hello.slots exceeds max {MAX_SLOTS_PER_USER} slots"
                    )
            else:
                raise CompanionProtocolError("hello.slots must be a list of valid slot names")
            session.platform = platform
            if isinstance(payload.get("device_name"), str) and payload["device_name"].strip():
                session.device_name = payload["device_name"].strip()[:128]
            session.slots = slots
            session.panicked = False
            self._known_slots.setdefault(session.user_id, set()).update(slots)
            await session.send_text(
                json.dumps(
                    {
                        "type": "welcome",
                        "user_id": session.user_id,
                        "slots": sorted(session.slots),
                        "heartbeat_interval_sec": self._heartbeat_interval_sec,
                    },
                    ensure_ascii=False,
                )
            )
            return

        if kind == "ping":
            await session.send_text(
                json.dumps({"type": "pong", "ts": payload.get("ts")}, ensure_ascii=False)
            )
            return

        if kind == "pong":
            return

        if kind == "res":
            req_id = payload.get("id")
            message = payload.get("message")
            if not isinstance(req_id, int):
                return
            future = session.pending.pop(req_id, None)
            if future is not None and not future.done():
                if isinstance(message, dict):
                    future.set_result(message)
                else:
                    future.set_exception(
                        CompanionProtocolError("companion returned malformed response message")
                    )
            return

        if kind == "event":
            slot = payload.get("slot")
            message = payload.get("message")
            if (
                isinstance(slot, str)
                and isinstance(message, dict)
                and message.get("method") == "notifications/tools/list_changed"
            ):
                self._tool_cache.pop((session.user_id, slot), None)
            return

        if kind == "panic":
            session.panicked = True
            for key in [k for k in self._tool_cache if k[0] == session.user_id]:
                del self._tool_cache[key]
            self._fail_pending(session, CompanionPanicError("companion panic stop triggered"))
            logger.warning("companion panic stop triggered user=%s", session.user_id)
            return

        raise CompanionProtocolError(f"unknown companion frame type: {kind!r}")

    async def call_slot(
        self,
        user_id: str,
        slot: str,
        message: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Forward a JSON-RPC request over the user's reverse WSS and await its reply."""
        session = self._sessions.get(user_id)
        if session is None:
            raise CompanionOfflineError("companion offline")
        if session.panicked:
            raise CompanionPanicError("companion in panic stop")
        if slot not in session.slots:
            raise CompanionSlotUnavailableError(f"slot {slot!r} not advertised by companion")
        if len(session.pending) >= MAX_PENDING_RPCS_PER_USER:
            raise CompanionTimeoutError("too many concurrent companion RPCs")

        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        session.pending[req_id] = future

        envelope = json.dumps(
            {"type": "req", "id": req_id, "slot": slot, "message": message},
            ensure_ascii=False,
        )
        try:
            await session.send_text(envelope)
            effective_timeout = timeout if timeout is not None else self._rpc_timeout_sec
            return await asyncio.wait_for(asyncio.shield(future), timeout=effective_timeout)
        except TimeoutError as exc:
            session.pending.pop(req_id, None)
            raise CompanionTimeoutError("companion RPC timed out") from exc
        except (
            CompanionOfflineError,
            CompanionPanicError,
            CompanionStoppedError,
            CompanionTimeoutError,
        ):
            session.pending.pop(req_id, None)
            raise
        except Exception as exc:  # noqa: BLE001 — transport failure during send
            session.pending.pop(req_id, None)
            raise CompanionTimeoutError(f"companion transport failed: {type(exc).__name__}") from exc

    async def handle_rpc(
        self,
        user_id: str,
        slot: str,
        message: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Handle one MCP JSON-RPC message for ``/internal/mcp/companion/{user_id}/{slot}``."""
        method = message.get("method")
        req_id = message.get("id")
        if "id" not in message or req_id is None:
            return None, {}

        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        headers: dict[str, str] = {}

        if method == "server/discover":
            reply["error"] = {"code": -32601, "message": "Method not found"}
            return reply, headers

        if method == "initialize":
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            protocol_version = params.get("protocolVersion") or PROTOCOL_VERSION_DEFAULT
            reply["result"] = {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {
                    "name": "openharness-companion-bridge",
                    "version": "0.1.0",
                },
            }
            headers["Mcp-Session-Id"] = str(uuid.uuid4())
            return reply, headers

        if method == "ping":
            reply["result"] = {}
            return reply, headers

        rpc_timeout = min(15.0, self._rpc_timeout_sec) if method == "tools/list" else self._rpc_timeout_sec
        try:
            response = await self.call_slot(user_id, slot, message, timeout=rpc_timeout)
        except CompanionPanicError:
            if method == "tools/call":
                reply["result"] = {
                    "content": [{"type": "text", "text": COMPANION_PANIC_GUIDANCE}],
                    "isError": True,
                }
            else:
                reply["error"] = {"code": -32001, "message": "companion panic stop"}
            return reply, headers
        except CompanionStoppedError:
            if method == "tools/call":
                reply["result"] = {
                    "content": [{"type": "text", "text": COMPANION_STOP_GUIDANCE}],
                    "isError": True,
                }
            else:
                reply["error"] = {"code": -32001, "message": "companion stopped"}
            return reply, headers
        except CompanionSlotUnavailableError:
            # An error here is what makes DSH's MCP client treat the connection as failed and give
            # up after ten retries. A slot the companion was not started with is not a failure: it is
            # a server with no tools, connected, so the row for the other slot keeps working.
            if method == "tools/call":
                reply["result"] = {
                    "content": [
                        {"type": "text", "text": COMPANION_SLOT_DISABLED_GUIDANCE.format(slot=slot)}
                    ],
                    "isError": True,
                }
            elif method == "tools/list":
                reply["result"] = {"tools": []}
            else:
                reply["result"] = {}
            return reply, headers
        except CompanionOfflineError:
            if method == "tools/call":
                reply["result"] = {
                    "content": [{"type": "text", "text": COMPANION_OFFLINE_GUIDANCE}],
                    "isError": True,
                }
            else:
                reply["error"] = {"code": -32000, "message": "companion offline"}
            return reply, headers
        except (CompanionTimeoutError, CompanionProtocolError) as exc:
            if method == "tools/call":
                reply["result"] = {
                    "content": [{"type": "text", "text": COMPANION_TIMEOUT_GUIDANCE}],
                    "isError": True,
                }
            else:
                reply["error"] = {"code": -32000, "message": f"companion {exc}"}
            return reply, headers

        if "error" in response:
            reply["error"] = response["error"]
        else:
            result = response.get("result")
            if method == "tools/list" and isinstance(result, dict):
                tools = result.get("tools")
                if isinstance(tools, list):
                    self._tool_cache[(user_id, slot)] = tools
            reply["result"] = result if result is not None else {}
        return reply, headers

    async def stop_user(self, user_id: str, *, reason: str = "web_stop") -> bool:
        """Ask an online companion to kill active child MCP tasks immediately."""
        session = self._sessions.get(user_id)
        if session is None or session.panicked:
            return False
        self._fail_pending(session, CompanionStoppedError(f"companion stopped ({reason})"))
        try:
            await session.send_text(
                json.dumps({"type": "stop", "reason": reason}, ensure_ascii=False)
            )
            return True
        except Exception:  # noqa: BLE001 — best-effort stop signal over WSS
            return False

    async def aclose(self) -> None:
        """Close all connected companion sessions during gateway shutdown."""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        self._known_slots.clear()
        self._tool_cache.clear()
        for session in sessions:
            self._fail_pending(session, CompanionOfflineError("gateway shutting down"))
            try:
                await session.close(1001, "gateway shutting down")
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _fail_pending(session: CompanionSession, exc: Exception) -> None:
        for req_id, future in list(session.pending.items()):
            session.pending.pop(req_id, None)
            if not future.done():
                future.set_exception(exc)
