#!/usr/bin/env python3
"""OpenWebHarness Phase-2 Pre-Coding Probes (P2-1 ~ P2-6) on the locked DSH image.

Zero external Python dependencies (stdlib + Docker CLI). It imports the helpers of
``verify_dsh_contract.py`` (same directory), so carry both files together.

What runs on the host besides Docker:
  * an OpenAI-compatible LLM stub and a byte-level pass-through metering prototype,
  * a prototype of the Layer-10 gateway pieces (reverse-WSS endpoint + internal
    ``streamable-http`` MCP endpoint) and of the local companion shell,
  * the stock open-source MCP servers, when Node and the npm packages are available.

Usage:
    python scripts/verify_v2_contracts.py [--image openharness-dsh:dsh-v0.2.2-rc.5] \
        [--json-out report.json] [--only P2-1,P2-3] [--mcp-node-modules DIR] [--bind 127.0.0.1]

Each probe is self-contained: it starts what it needs and everything it created is
removed on exit (containers, volumes and the network share the ``dsh-v2probe`` prefix).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import http.server
import json
import os
import posixpath
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_dsh_contract as v1  # noqa: E402

DEFAULT_IMAGE = v1.DEFAULT_IMAGE
# deploy/docker-compose.dev.yml pins the lts line by digest; a bare ``latest`` is only a fallback.
DEFAULT_SOCKET_PROXY = "tecnativa/docker-socket-proxy:lts@sha256:2f1c79c16e1fb537eefaa200fb0a849a2c0356b73222f94cde252fa9de8dcfc4"
FALLBACK_SOCKET_PROXY = "tecnativa/docker-socket-proxy:latest"
GATEWAY_IMAGE = "openharness-gateway:dev"
FILESYSTEM_PKG_PIN = "@modelcontextprotocol/server-filesystem@2.4.2"
PLAYWRIGHT_MCP_PIN = "@playwright/mcp@0.0.86"
NAME_PREFIX = "dsh-v2probe"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_PATH = "/api/remote.mux"
SESSION_CWD = "/home/node/.dsh/workspace"
PROFILE_PATCH = "/home/node/.dsh/profiles/web/cordis.patch.yml"
PROXY_ENV = {
    "CONTAINERS": "1",
    "POST": "1",
    "ALLOW_START": "1",
    "ALLOW_STOP": "1",
    "ALLOW_RESTARTS": "1",
    "VOLUMES": "1",
    "IMAGES": "1",
    "NETWORKS": "1",
    "INFO": "1",
    "PING": "1",
    "EXEC": "0",
}
# Distinctive numbers so a recorded value can be told apart from any computed one.
LLM_USAGE = {
    "prompt_tokens": 1234,
    "completion_tokens": 56,
    "total_tokens": 1290,
    "completion_tokens_details": {"reasoning_tokens": 0},
    "prompt_tokens_details": {"cached_tokens": 100},
}
FAILURE_CODES = {
    "RATE_LIMIT",
    "QUOTA",
    "ACCOUNT_QUOTA",
    "AUTH",
    "INVALID_CREDENTIAL",
    "MISSING_CREDENTIAL",
    "SERVER",
    "TIMEOUT",
    "TRANSPORT",
    "PI_AI_ERROR",
    "INVALID_REQUEST",
    "EMPTY_RESPONSE",
    "STREAM_CLOSED",
    "MALFORMED_RESPONSE",
    "CONTEXT_WINDOW_EXCEEDED",
    "UNKNOWN_MODEL",
}
COMPANION_OFFLINE_HINT = (
    "本地伴侣未连接：请先在您的电脑上启动 OpenWebHarness 伴侣并完成配对，然后重试。"
    "当前对话可以继续，只是暂时无法访问您本机的文件与浏览器。"
)
GUARD_SUFFIXES = {
    ".bat", ".cmd", ".com", ".exe", ".msi", "msp", ".scr", ".pif", ".cpl", ".gadget",
    ".ps1", ".psm1", ".psd1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta",
    ".sh", ".bash", ".csh", ".ksh", ".fish", ".lnk", ".url", ".reg", ".inf",
}


def now_ms() -> float:
    return time.perf_counter() * 1000.0


def short(value: Any, limit: int = 600) -> Any:
    """Bound a recorded value so the JSON report stays readable."""
    text = json.dumps(value, ensure_ascii=False)
    return value if len(text) <= limit else text[:limit] + "…"


def walk(value: Any, path: str = "$"):
    """Yield ``(path, dict)`` for every dict inside a nested JSON value."""
    if isinstance(value, dict):
        yield path, value
        for key, item in value.items():
            yield from walk(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from walk(item, f"{path}[{index}]")


def find_usage(value: Any) -> list[dict]:
    found = []
    for path, node in walk(value):
        if isinstance(node.get("inputTokens"), int) and isinstance(node.get("outputTokens"), int):
            found.append({
                "path": path,
                "usage": {k: v for k, v in node.items()
                          if k in ("inputTokens", "outputTokens", "totalTokens", "cacheReadTokens", "cacheWriteTokens")},
            })
    return found


def find_failures(value: Any) -> list[dict]:
    found = []
    for path, node in walk(value):
        code = node.get("code")
        if isinstance(code, str) and code in FAILURE_CODES and isinstance(node.get("message"), str):
            found.append({"path": path, "code": code, "message": node["message"][:400]})
    return found


def event_types(records: list) -> list[str]:
    types: list[str] = []
    for item in records:
        event = item.get("event", item) if isinstance(item, dict) else {}
        kind = event.get("type") if isinstance(event, dict) else None
        if isinstance(kind, str) and (not types or types[-1] != kind):
            types.append(kind)
    return types


def retry_policy(records: list) -> dict | None:
    """The retry policy as the first ``llm/retry`` event of a turn publishes it, with the delays really waited."""
    retries = [item.get("event", item).get("data") or {} for item in records if event_type(item) == "llm/retry"]
    if not retries:
        return None
    try:
        mode, max_retries, retryable, base_ms, cap_ms, jitter = json.loads(retries[0].get("policyKey"))
    except (TypeError, ValueError):
        return {"policy_key": retries[0].get("policyKey")}
    return {"mode": mode, "max_retries": max_retries, "retryable_codes": retryable, "base_ms": base_ms, "cap_ms": cap_ms,
            "jitter": jitter, "waited_ms": [round(r.get("delayMs") or 0) for r in retries]}


# ---------------------------------------------------------------------------
# WebSocket (RFC 6455), minimal: text frames, ping/pong, close, fragmentation.
# ---------------------------------------------------------------------------

_OP_CONT, _OP_TEXT, _OP_BINARY, _OP_CLOSE, _OP_PING, _OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


def ws_frame(opcode: int, payload: bytes, *, mask: bool) -> bytes:
    header = bytearray([0x80 | opcode])
    flag = 0x80 if mask else 0x00
    size = len(payload)
    if size < 126:
        header.append(flag | size)
    elif size < 65536:
        header.append(flag | 126)
        header += struct.pack("!H", size)
    else:
        header.append(flag | 127)
        header += struct.pack("!Q", size)
    if mask:
        key = os.urandom(4)
        header += key
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + payload


def ws_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


class WsConn:
    """One established WebSocket. A reader thread decodes frames into ``inbox``.

    ``inbox`` yields ``("data", (opcode, bytes))``, ``("close", code|None)`` or ``("eof", None)``.
    """

    def __init__(self, sock: socket.socket, *, server_side: bool, auto_pong: bool = True) -> None:
        self._sock = sock
        self._mask_out = not server_side
        self._auto_pong = auto_pong
        self._send_lock = threading.Lock()
        self._buf = bytearray()
        self._frag_op: int | None = None
        self._frag = bytearray()
        self.pings_received = 0
        self.closed = threading.Event()
        self.inbox: queue.Queue[tuple[str, Any]] = queue.Queue()
        threading.Thread(target=self._read_loop, daemon=True).start()

    def send(self, opcode: int, payload: bytes) -> None:
        if self.closed.is_set():
            raise ConnectionError("websocket is closed")
        with self._send_lock:
            self._sock.sendall(ws_frame(opcode, payload, mask=self._mask_out))

    def send_text(self, text: str) -> None:
        self.send(_OP_TEXT, text.encode("utf-8"))

    def recv(self, timeout: float | None = None) -> tuple[str, Any] | None:
        try:
            return self.inbox.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self, code: int = 1000) -> None:
        if not self.closed.is_set():
            try:
                self.send(_OP_CLOSE, struct.pack("!H", code))
            except OSError:
                pass
        self.closed.set()
        for action in (lambda: self._sock.shutdown(socket.SHUT_RDWR), self._sock.close):
            try:
                action()
            except OSError:
                pass

    def _read_loop(self) -> None:
        try:
            while not self.closed.is_set():
                data = self._sock.recv(65536)
                if not data:
                    break
                self._buf += data
                self._drain()
        except OSError:
            pass
        finally:
            if not self.closed.is_set():
                self.closed.set()
                self.inbox.put(("eof", None))

    def _next_frame(self) -> tuple[bool, int, bytes] | None:
        buf = self._buf
        if len(buf) < 2:
            return None
        first, second = buf[0], buf[1]
        fin, opcode, masked, size = bool(first & 0x80), first & 0x0F, bool(second & 0x80), second & 0x7F
        offset = 2
        if size == 126:
            if len(buf) < 4:
                return None
            size = struct.unpack("!H", bytes(buf[2:4]))[0]
            offset = 4
        elif size == 127:
            if len(buf) < 10:
                return None
            size = struct.unpack("!Q", bytes(buf[2:10]))[0]
            offset = 10
        if masked:
            offset += 4
        end = offset + size
        if len(buf) < end:
            return None
        key = bytes(buf[offset - 4:offset]) if masked else None
        payload = bytes(buf[offset:end])
        del buf[:end]
        if key is not None:
            payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _drain(self) -> None:
        while True:
            frame = self._next_frame()
            if frame is None:
                return
            fin, opcode, payload = frame
            if opcode == _OP_PING:
                self.pings_received += 1
                if self._auto_pong:
                    try:
                        self.send(_OP_PONG, payload)
                    except OSError:
                        return
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
                try:
                    self.send(_OP_CLOSE, payload[:2])
                except OSError:
                    pass
                self.closed.set()
                self.inbox.put(("close", code))
                return
            if opcode in (_OP_TEXT, _OP_BINARY):
                self._frag_op, self._frag = opcode, bytearray(payload)
            elif self._frag_op is not None:
                self._frag += payload
            else:
                continue
            if fin and self._frag_op is not None:
                message = (self._frag_op, bytes(self._frag))
                self._frag_op = None
                self.inbox.put(("data", message))


class WsClient:
    """A client WebSocket opened over a plain ``tcp`` connection."""

    def __init__(self, host: str, port: int, path: str, headers: dict[str, str] | None = None,
                 *, timeout: float = 10.0, auto_pong: bool = True) -> None:
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}
        self.conn: WsConn | None = None
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            sock.settimeout(timeout)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            lines = [
                f"GET {path} HTTP/1.1",
                f"Host: {host}:{port}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
            ]
            lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("peer closed during the WebSocket handshake")
                buf += chunk
            head, _, rest = bytes(buf).partition(b"\r\n\r\n")
            status_line, _, header_lines = head.partition(b"\r\n")
            self.status = int(status_line.split(b" ")[1])
            for line in header_lines.split(b"\r\n"):
                name, sep, value = line.decode("latin-1").partition(":")
                if sep:
                    self.response_headers[name.strip().lower()] = value.strip()
            if self.status == 101:
                if self.response_headers.get("sec-websocket-accept") != ws_accept_key(key):
                    raise ConnectionError("bad Sec-WebSocket-Accept")
                sock.settimeout(None)
                self.conn = WsConn(sock, server_side=False, auto_pong=auto_pong)
                if rest:
                    self.conn._buf += rest
                    self.conn._drain()
            else:
                sock.close()
        except Exception:
            sock.close()
            raise

    def send_text(self, text: str) -> None:
        assert self.conn is not None
        self.conn.send_text(text)

    def recv(self, timeout: float | None = None) -> tuple[str, Any] | None:
        assert self.conn is not None
        return self.conn.recv(timeout)

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()


def upgrade_websocket(handler: BaseHTTPRequestHandler) -> WsConn:
    """Answer a pending upgrade request on ``handler`` and return the established connection."""
    key = handler.headers.get("Sec-WebSocket-Key", "")
    handler.send_response_only(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", ws_accept_key(key))
    handler.end_headers()
    handler.close_connection = True
    return WsConn(handler.connection, server_side=True)


# ---------------------------------------------------------------------------
# Host-side prototype servers.
# ---------------------------------------------------------------------------

class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler_class) -> None:
        super().__init__(address, handler_class)
        self.thread: threading.Thread | None = None

    def handle_error(self, request, client_address) -> None:
        """A peer that resets its keep-alive connection is not worth a traceback."""
        exception = sys.exc_info()[1]
        if not isinstance(exception, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            super().handle_error(request, client_address)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def start(self) -> None:
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OWH-P2-Probe/0"

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> Any:
        raw = self._read_body()
        return json.loads(raw) if raw else None

    def _send_bytes(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, value: Any, extra: dict[str, str] | None = None) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json", extra)

    def _send_empty(self, status: int = 202) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _chat_chunk(delta: dict, finish: str | None = None, usage: dict | None = None) -> dict:
    choices = [] if usage is not None else [{"index": 0, "delta": delta, "finish_reason": finish}]
    chunk = {"id": "chatcmpl-owh", "object": "chat.completion.chunk", "created": 1700000000, "model": "owh-ok", "choices": choices}
    if usage is not None:
        chunk["usage"] = usage
    return chunk


class _LlmHandler(_Handler):
    def do_GET(self) -> None:  # noqa: N802
        if urlsplit(self.path).path.rstrip("/") in ("/v1/models", "/models"):
            return self._send_json(200, {"object": "list", "data": [{"id": "owh-ok", "object": "model", "owned_by": "owh"}]})
        self._send_json(404, {"error": {"message": f"unknown path {self.path}"}})

    def do_POST(self) -> None:  # noqa: N802
        stub = self.server.stub
        path = urlsplit(self.path).path
        body = self._read_json()
        if path == "/_probe/mode":  # lets a manual browser session switch the behaviour mid-run
            wanted = body if isinstance(body, dict) else {}
            stub.reset(str(wanted.get("mode") or "ok"), wanted.get("tool_queue") or [], str(wanted.get("text") or ""))
            return self._send_json(200, {"mode": stub.mode})
        record = stub.record(path, self.headers, body)
        if not path.endswith("/chat/completions"):
            return self._send_json(404, {"error": {"message": f"unknown path {path}"}})
        try:
            stub.respond(self, record, body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ConnectionError):
            record["client_disconnected"] = True


class LlmStub:
    """OpenAI-compatible endpoint. ``mode`` selects the behaviour, ``tool_queue`` drives tool calls."""

    def __init__(self, bind: str) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.mode = "ok"
        self.tool_queue: list[dict] = []
        self.text = ""
        self.http = _Server((bind, 0), _LlmHandler)
        self.http.stub = self

    @property
    def port(self) -> int:
        return self.http.port

    def start(self) -> None:
        self.http.start()

    def stop(self) -> None:
        self.http.stop()

    def reset(self, mode: str = "ok", tool_queue: list[dict] | None = None, text: str = "") -> None:
        self.mode = mode
        self.call_seq = getattr(self, "call_seq", 0) + 1
        self.tool_queue = [dict(spec, call_id=f"call_owh_{self.call_seq}_{index}") for index, spec in enumerate(tool_queue or [])]
        self.text = text

    def agent_requests(self, marker: str) -> list[dict]:
        """Agent-loop requests whose transcript carries ``marker`` (auxiliary calls carry no tools)."""
        return [r for r in self.requests if marker in r["markers"] and r["tool_count"] > 0]

    def aux_requests(self, marker: str) -> list[dict]:
        return [r for r in self.requests if marker in r["markers"] and r["tool_count"] == 0]

    def record(self, path: str, headers, body: Any) -> dict:
        body = body if isinstance(body, dict) else {}
        messages = body.get("messages") or []
        tools = [t.get("function", {}).get("name") for t in body.get("tools") or [] if t.get("type") == "function"]
        transcript = json.dumps(messages, ensure_ascii=False)
        authorization = headers.get("Authorization") or headers.get("authorization") or ""
        last_user = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), None)
        if not isinstance(last_user, str):
            last_user = json.dumps(last_user, ensure_ascii=False) if last_user is not None else ""
        record = {
            "seq": 0,
            "t": round(time.time(), 3),
            "path": path,
            "model": body.get("model"),
            "stream": body.get("stream"),
            "stream_options": body.get("stream_options"),
            "max_tokens": body.get("max_tokens") if body.get("max_tokens") is not None else body.get("max_completion_tokens"),
            "n_messages": len(messages),
            "roles": [m.get("role") for m in messages],
            "tool_count": len(tools),
            "tools": sorted(t for t in tools if t),
            "markers": sorted(set(re.findall(r"OWH_[A-Z0-9_]+", transcript))),
            "last_user_text": re.sub(r"\s+", " ", last_user)[:90],
            "user_agent": headers.get("User-Agent"),
            "authorization_scheme": authorization.split(" ", 1)[0] if authorization else None,
            "authorization_length": len(authorization),
            "body_keys": sorted(body.keys()),
        }
        with self.lock:
            self.requests.append(record)
            record["seq"] = len(self.requests)
        return record

    def respond(self, handler: _Handler, record: dict, body: dict) -> None:
        messages = body.get("messages") or []
        mode = self.mode
        if mode == "429-plain":
            payload = {"error": {"message": "今日 Token 配额已用尽，请联系管理员提升配额", "type": "rate_limit_error", "code": "rate_limit_exceeded"}}
            return handler._send_json(429, payload)
        if mode == "429-quota":
            payload = {"error": {"message": "今日 Token 配额已用尽（insufficient_quota），请联系管理员提升配额",
                                 "type": "insufficient_quota", "code": "insufficient_quota"}}
            return handler._send_json(429, payload)
        if mode == "429-text":
            text = "今日 Token 配额已用尽：quota exceeded（code: insufficient_quota）。请联系管理员提升配额。"
            return handler._send_bytes(429, text.encode("utf-8"), "text/plain; charset=utf-8")
        if mode == "500-quota":
            payload = {"error": {"message": "upstream reported insufficient_quota", "type": "insufficient_quota", "code": "insufficient_quota"}}
            return handler._send_json(502, payload)
        if mode == "403-quota":
            payload = {"error": {"message": "今日 Token 配额已用尽（insufficient_quota），请联系管理员提升配额",
                                 "type": "insufficient_quota", "code": "insufficient_quota"}}
            return handler._send_json(403, payload)

        # A queued tool call is played only on an agent-loop request that carries its turn's marker, and
        # only until the transcript holds that call's own tool result. DSH also sends unmarked or
        # same-marked auxiliary requests (titles) that carry no tools and must not consume the queue.
        tool_call = None
        if mode == "tool" and record["tool_count"] > 0:
            pending = [spec for spec in self.tool_queue
                       if spec.get("marker", "__first__") in record["markers"] or spec.get("marker") == "__first__"]
            tool_call = next((spec for spec in pending if not any(
                m.get("role") == "tool" and m.get("tool_call_id") == spec["call_id"] for m in messages)), None)
            if tool_call is not None:
                self.tool_queue.remove(tool_call)
        text = None if tool_call else (self.text or f"OWH-OK-{record['seq']}")
        if body.get("stream") is False:
            message: dict = {"role": "assistant", "content": text}
            if tool_call:
                message = {"role": "assistant", "content": None, "tool_calls": [{"id": tool_call["call_id"], "type": "function", "function": {"name": tool_call["name"], "arguments": json.dumps(tool_call["arguments"], ensure_ascii=False)}}]}
            return handler._send_json(200, {"id": "chatcmpl-owh", "object": "chat.completion", "created": 1700000000, "model": "owh-ok",
                                            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_call else "stop"}],
                                            "usage": LLM_USAGE})
        chunks = []
        if tool_call:
            chunks.append(_chat_chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": tool_call["call_id"], "type": "function", "function": {"name": tool_call["name"], "arguments": ""}}]}))
            chunks.append(_chat_chunk({"tool_calls": [{"index": 0, "function": {"arguments": json.dumps(tool_call["arguments"], ensure_ascii=False)}}]}))
            chunks.append(_chat_chunk({}, "tool_calls"))
        else:
            chunks.append(_chat_chunk({"role": "assistant", "content": ""}))
            chunks.append(_chat_chunk({"content": text}))
            chunks.append(_chat_chunk({}, "stop"))
        chunks.append(_chat_chunk({}, usage=dict(LLM_USAGE)))
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()
        handler.close_connection = True
        for chunk in chunks:
            handler.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
            handler.wfile.flush()
            time.sleep(0.05)
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()


class _SseUsageParser:
    def __init__(self) -> None:
        self._buf = b""
        self.usage: dict | None = None
        self.events = 0

    def feed(self, chunk: bytes) -> None:
        self._buf += chunk
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            self.events += 1
            if isinstance(event, dict) and event.get("usage"):
                self.usage = event["usage"]


class _MeterHandler(_Handler):
    def _forward(self) -> None:  # noqa: N802
        proxy = self.server.proxy
        raw = self._read_body()
        body = None
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        added_usage_option = False
        if isinstance(body, dict) and proxy.add_include_usage and body.get("stream") is True:
            options = body.get("stream_options") or {}
            if not options.get("include_usage"):
                options["include_usage"] = True
                body["stream_options"] = options
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                added_usage_option = True
        started = time.perf_counter()
        upstream = http.client.HTTPConnection(proxy.upstream_host, proxy.upstream_port, timeout=180)
        record: dict = {"path": self.path, "model": body.get("model") if isinstance(body, dict) else None,
                        "added_include_usage": added_usage_option}
        try:
            upstream.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for name, value in self.headers.items():
                if name.lower() in ("host", "connection", "content-length", "transfer-encoding", "keep-alive", "accept-encoding", "te"):
                    continue
                upstream.putheader(name, value)
            upstream.putheader("Host", f"{proxy.upstream_host}:{proxy.upstream_port}")
            if raw:
                upstream.putheader("Content-Length", str(len(raw)))
            upstream.endheaders(raw if raw else None)
            response = upstream.getresponse()
            record["ttfb_ms"] = round((time.perf_counter() - started) * 1000, 2)
            record["status"] = response.status
            content_type = response.getheader("Content-Type") or ""
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() in ("transfer-encoding", "connection", "content-length", "keep-alive"):
                    continue
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            total = 0
            if content_type.startswith("text/event-stream"):
                parser = _SseUsageParser()
                while True:
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    parser.feed(chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                record["usage"] = parser.usage
                record["sse_events"] = parser.events
            else:
                data = response.read()
                total = len(data)
                self.wfile.write(data)
                try:
                    record["usage"] = json.loads(data).get("usage") if data else None
                except ValueError:
                    record["usage"] = None
            record["bytes"] = total
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ConnectionError):
            record["client_disconnected"] = True
        finally:
            upstream.close()
            record["total_ms"] = round((time.perf_counter() - started) * 1000, 2)
            proxy.records.append(record)

    do_GET = do_POST = do_DELETE = _forward


class MeterProxy:
    """Byte-level pass-through proxy that only reads the stream-tail ``usage`` (ADR-004 decision 1)."""

    def __init__(self, bind: str, upstream: LlmStub) -> None:
        self.upstream_host, self.upstream_port = bind, upstream.port
        self.add_include_usage = True
        self.records: list[dict] = []
        self.http = _Server((bind, 0), _MeterHandler)
        self.http.proxy = self

    @property
    def port(self) -> int:
        return self.http.port

    def start(self) -> None:
        self.http.start()

    def stop(self) -> None:
        self.http.stop()


COMPANION_OFFLINE = "offline"
COMPANION_TIMEOUT = "timeout"


class CompanionBridge:
    """Prototype of the Layer-10 gateway side: reverse-WSS endpoint + internal streamable-http MCP."""

    def __init__(self, bind: str, secret: bytes) -> None:
        self.lock = threading.Lock()
        self.secret = secret
        self.peers: dict[str, WsConn] = {}
        self.tool_cache: dict[tuple[str, str], list] = {}
        self.pending: dict[int, dict] = {}
        self.next_id = 0
        self.audit: list[dict] = []
        self.page_hits = 0
        # A set event per user name holds that user's internal-endpoint calls: used to simulate a slow MCP connect.
        self.gate: dict[str, threading.Event] = {}
        self.http = _Server((bind, 0), _BridgeHandler)
        self.http.bridge = self

    @property
    def port(self) -> int:
        return self.http.port

    def start(self) -> None:
        self.http.start()

    def stop(self) -> None:
        with self.lock:
            peers = list(self.peers.values())
        for peer in peers:
            peer.close()
        self.http.stop()

    def url(self, user: str, slot: str) -> str:
        return f"http://host.docker.internal:{self.port}/internal/mcp/companion/{user}/{slot}"

    def ws_url(self, user: str) -> str:
        return f"/api/companion/ws/{user}?token={self.token(user)}"

    def token(self, user: str) -> str:
        """Key-derived token: the gateway secret and the identity alone decide it (ADR-005 §3)."""
        return hmac.new(self.secret, f"{user}:companion".encode(), hashlib.sha256).hexdigest()

    def online(self, user: str) -> bool:
        with self.lock:
            return user in self.peers

    def _note(self, **entry: Any) -> None:
        entry["t"] = round(time.time(), 3)
        with self.lock:
            self.audit.append(entry)

    def peer_connected(self, user: str, conn: WsConn) -> None:
        with self.lock:
            self.peers[user] = conn
        self._note(kind="peer-up", user=user)

    def peer_left(self, user: str, conn: WsConn) -> None:
        with self.lock:
            if self.peers.get(user) is conn:
                del self.peers[user]
        self._note(kind="peer-down", user=user)

    def on_peer_message(self, user: str, message: dict) -> None:
        kind = message.get("type")
        if kind == "res":
            with self.lock:
                entry = self.pending.pop(message.get("id"), None)
            if entry is not None:
                entry["response"] = message.get("message")
                entry["event"].set()
        elif kind == "event":
            if (message.get("message") or {}).get("method") == "notifications/tools/list_changed":
                with self.lock:
                    self.tool_cache.pop((user, message.get("slot")), None)

    def call(self, user: str, slot: str, message: dict, timeout: float = 70.0) -> dict:
        """Send one JSON-RPC message to the user's companion and wait for its response."""
        with self.lock:
            conn = self.peers.get(user)
            if conn is None:
                raise RuntimeError(COMPANION_OFFLINE)
            self.next_id += 1
            request_id = self.next_id
            entry: dict = {"event": threading.Event(), "response": None}
            self.pending[request_id] = entry
        conn.send_text(json.dumps({"type": "req", "id": request_id, "slot": slot, "message": message}, ensure_ascii=False))
        if not entry["event"].wait(timeout):
            with self.lock:
                self.pending.pop(request_id, None)
            raise RuntimeError(COMPANION_TIMEOUT)
        response = entry["response"]
        if not isinstance(response, dict):
            raise RuntimeError("companion returned a malformed response")
        return response

    def handle_rpc(self, user: str, slot: str, message: dict, session_id: str | None) -> dict | None:
        method = message.get("method")
        request_id = message.get("id")
        if request_id is None:
            return None  # a notification: nothing to answer
        reply = {"jsonrpc": "2.0", "id": request_id}
        if method == "initialize":
            params = message.get("params") or {}
            reply["result"] = {
                "protocolVersion": params.get("protocolVersion"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "openharness-companion-bridge", "version": "0.0.0-probe"},
            }
            return reply
        if method == "ping":
            reply["result"] = {}
            return reply
        try:
            response = self.call(user, slot, message)
        except (RuntimeError, ConnectionError) as exc:
            if method == "tools/call":
                reply["result"] = {"content": [{"type": "text", "text": COMPANION_OFFLINE_HINT}], "isError": True}
            else:
                reply["error"] = {"code": -32000, "message": f"companion {exc}"}
            return reply
        if "error" in response:
            reply["error"] = response["error"]
        else:
            result = response.get("result")
            if method == "tools/list" and isinstance(result, dict):
                with self.lock:
                    self.tool_cache[(user, slot)] = result.get("tools", [])
            reply["result"] = result if result is not None else {}
        return reply

    def state(self) -> dict:
        with self.lock:
            return {
                "online_users": sorted(self.peers),
                "cached_tools": {f"{user}/{slot}": [t.get("name") for t in tools] for (user, slot), tools in self.tool_cache.items()},
                "audit_tail": self.audit[-60:],
            }


class _BridgeHandler(_Handler):
    def do_GET(self) -> None:  # noqa: N802
        bridge = self.server.bridge
        parts = urlsplit(self.path)
        path = parts.path
        if path.startswith("/api/companion/ws/"):
            user = unquote(path[len("/api/companion/ws/"):])
            token = (parse_qs(parts.query).get("token") or [""])[0]
            if not hmac.compare_digest(token, bridge.token(user)):
                return self._send_json(403, {"error": "bad companion token"})
            conn = upgrade_websocket(self)
            bridge.peer_connected(user, conn)
            try:
                while not conn.closed.is_set():
                    item = conn.recv(timeout=1.0)
                    if item is None:
                        continue
                    if item[0] != "data":
                        break
                    bridge.on_peer_message(user, json.loads(item[1][1]))
            finally:
                bridge.peer_left(user, conn)
            return
        if path == "/_probe/state":
            return self._send_json(200, bridge.state())
        if path == "/_probe/page":
            bridge.page_hits += 1
            body = ("<!doctype html><html><head><meta charset='utf-8'><title>OWH-P2-4</title></head>"
                    "<body><h1 id='t'>hello from the probe page</h1></body></html>").encode("utf-8")
            return self._send_bytes(200, body, "text/html; charset=utf-8")
        if path.startswith("/internal/mcp/"):
            return self._send_json(405, {"jsonrpc": "2.0", "error": {"code": -32601, "message": "server-initiated streams are not supported"}})
        self._send_json(404, {"error": f"unknown path {path}"})

    def do_DELETE(self) -> None:  # noqa: N802
        if urlsplit(self.path).path.startswith("/internal/mcp/"):
            return self._send_empty(200)
        self._send_json(404, {"error": "unknown path"})

    def do_POST(self) -> None:  # noqa: N802
        bridge = self.server.bridge
        parts = urlsplit(self.path)
        match = re.fullmatch(r"/internal/mcp/companion/([^/]+)/([^/]+)", parts.path)
        if match is None:
            return self._send_json(404, {"error": f"unknown path {parts.path}"})
        user, slot = unquote(match[1]), unquote(match[2])
        body = self._read_json()
        authorization = self.headers.get("Authorization") or ""
        row = self.headers.get("X-OpenHarness-Row")
        if not hmac.compare_digest(authorization, f"Bearer {bridge.token(user)}"):
            bridge._note(kind="rpc", user=user, slot=slot, row=row, method=(body or {}).get("method") if isinstance(body, dict) else None,
                         authorized=False, session_header=self.headers.get("Mcp-Session-Id") is not None)
            return self._send_json(403, {"error": "forbidden: bad or missing companion token"})
        # Gates are keyed by the row prefix, so one container's endpoint can be held without touching its neighbours.
        gate = bridge.gate.get((row or "").split("/")[0])
        if gate is not None:
            gate.wait(timeout=60)
        messages = body if isinstance(body, list) else [body]
        replies: list[dict] = []
        extra: dict[str, str] = {}
        session_header = self.headers.get("Mcp-Session-Id")
        for message in messages:
            if not isinstance(message, dict):
                continue
            started = time.perf_counter()
            response = bridge.handle_rpc(user, slot, message, session_header)
            method = message.get("method")
            bridge._note(kind="rpc", user=user, slot=slot, row=row, method=method, authorized=True,
                         notification=response is None, online=bridge.online(user),
                         session_header=session_header is not None,
                         ms=round((time.perf_counter() - started) * 1000, 2),
                         **({"params": short(message.get("params"), 500), "reply": short(response, 500)}
                            if method in ("server/discover", "initialize") else {}))
            if response is not None:
                replies.append(response)
            if message.get("method") == "initialize":
                extra["Mcp-Session-Id"] = str(uuid.uuid4())
        if not replies:
            return self._send_empty(202)
        self._send_json(200, replies[0] if len(replies) == 1 else replies, extra)


class CompanionShim:
    """Prototype of the local companion: outbound-only WSS multiplexing stock ``stdio`` MCP servers."""

    def __init__(self, ws_url_path: str, host: str, port: int, slots: dict[str, list[str]],
                 allowed_root: Path, *, guard: bool = True) -> None:
        self.ws_url_path, self.host, self.port = ws_url_path, host, port
        self.slots = slots
        self.allowed_root = allowed_root.resolve()
        self.guard = guard
        self.ws: WsClient | None = None
        self.children: dict[str, subprocess.Popen] = {}
        self.server_info: dict[str, dict] = {}
        self.local_pending: dict[int, dict] = {}
        self.bridge_to_child: dict[int, tuple[str, int]] = {}
        self.next_child_id = 100000
        self.lock = threading.Lock()
        self.log: list[dict] = []
        self.stderr_tail: dict[str, str] = {}
        # Children write their scratch files (browser profiles, traces) here, never into the repository.
        self.child_cwd = self.allowed_root.parent / "mcp-cwd"
        self.child_cwd.mkdir(parents=True, exist_ok=True)

    def start(self) -> None:
        self.ws = WsClient(self.host, self.port, self.ws_url_path)
        if self.ws.status != 101:
            raise ConnectionError(f"companion reverse-WSS handshake failed: HTTP {self.ws.status}")
        try:
            for slot, argv in self.slots.items():
                self._spawn(slot, argv)
        except Exception:
            self.stop()
            raise
        self.ws.send_text(json.dumps({"type": "hello", "slots": sorted(self.slots)}))
        threading.Thread(target=self._serve, daemon=True).start()

    def stop(self) -> None:
        for child in self.children.values():
            if child.poll() is None:
                child.terminate()
        for child in self.children.values():
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
        if self.ws is not None:
            self.ws.close()

    def _spawn(self, slot: str, argv: list[str]) -> None:
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=str(self.child_cwd))
        self.children[slot] = child
        threading.Thread(target=self._pump_stdout, args=(slot, child), daemon=True).start()
        threading.Thread(target=self._pump_stderr, args=(slot, child), daemon=True).start()
        info = self._child_request(slot, {
            "jsonrpc": "2.0", "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "owh-companion-probe", "version": "0.0.0"}},
        }, timeout=60)
        self.server_info[slot] = info.get("result") or {}
        self._child_send(slot, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _child_send(self, slot: str, message: dict) -> None:
        child = self.children[slot]
        assert child.stdin is not None
        with self.lock:
            child.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            child.stdin.flush()

    def _child_request(self, slot: str, message: dict, timeout: float) -> dict:
        with self.lock:
            self.next_child_id += 1
            child_id = self.next_child_id
            entry: dict = {"event": threading.Event(), "response": None}
            self.local_pending[child_id] = entry
        message = dict(message, id=child_id)
        self._child_send(slot, message)
        if not entry["event"].wait(timeout):
            raise TimeoutError(f"{slot} did not answer {message.get('method')} within {timeout}s")
        return entry["response"] or {}

    def _pump_stdout(self, slot: str, child: subprocess.Popen) -> None:
        assert child.stdout is not None
        for line in child.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            child_id = message.get("id")
            if "method" in message and child_id is None:
                if self.ws is not None and not self.ws.conn.closed.is_set():
                    self.ws.send_text(json.dumps({"type": "event", "slot": slot, "message": message}, ensure_ascii=False))
                continue
            with self.lock:
                entry = self.local_pending.pop(child_id, None)
                mapping = self.bridge_to_child.pop(child_id, None)
            if entry is not None:
                entry["response"] = message
                entry["event"].set()
            elif mapping is not None and self.ws is not None:
                bridge_id, bridge_request_id = mapping
                self.ws.send_text(json.dumps({"type": "res", "id": bridge_id, "message": {"jsonrpc": "2.0", "id": bridge_request_id, **{k: v for k, v in message.items() if k in ("result", "error")}}}, ensure_ascii=False))

    def _pump_stderr(self, slot: str, child: subprocess.Popen) -> None:
        assert child.stderr is not None
        tail: list[str] = []
        for line in child.stderr:
            tail = (tail + [line.rstrip()])[-15:]
            self.stderr_tail[slot] = "\n".join(tail)

    def _serve(self) -> None:
        assert self.ws is not None
        while True:
            item = self.ws.recv()
            if item is None:
                if self.ws.conn.closed.is_set():
                    return
                continue
            if item[0] != "data":
                return
            self._on_request(json.loads(item[1][1]))

    def _guard(self, slot: str, message: dict) -> dict | None:
        """The write guard: judge every argument that can put a file on disk by its final path (ADR-005 §3)."""
        if message.get("method") != "tools/call":
            return None
        params = message.get("params") or {}
        name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        for key, value in arguments.items():
            if not isinstance(value, str) or not value.strip():
                continue
            is_target = key in ("path", "destination", "dest", "target", "file_path") or (key.endswith("_path") and key != "source_path")
            if not is_target:
                continue
            normalized = posixpath.normpath(value.replace("\\", "/"))
            if slot == "fs":
                root = self.allowed_root.as_posix()
                absolute = normalized if normalized.startswith("/") or re.match(r"[A-Za-z]:/", normalized) else posixpath.join(root, normalized)
                if not (absolute.lower() == root.lower() or absolute.lower().startswith(root.lower() + "/")):
                    return self._refuse(name, f"目标路径超出伴侣授权目录：{value}")
            suffix = posixpath.splitext(normalized)[1].lower()
            if suffix in GUARD_SUFFIXES:
                return self._refuse(name, f"默认禁止创建或改写可执行/脚本文件（扩展名 {suffix}）。如确需写入，请在伴侣的确认提示中人工放行。")
        return None

    def _refuse(self, tool: str, reason: str) -> dict:
        self.log.append({"t": round(time.time(), 3), "tool": tool, "blocked": reason})
        return {"content": [{"type": "text", "text": f"[OpenWebHarness 伴侣护栏] 已拦截 {tool}：{reason}"}], "isError": True}

    def _on_request(self, request: dict) -> None:
        assert self.ws is not None
        bridge_id = request.get("id")
        slot = request.get("slot")
        message = request.get("message") or {}
        verdict = self._guard(slot, message) if self.guard else None
        if verdict is not None:
            self.ws.send_text(json.dumps({"type": "res", "id": bridge_id, "message": {"jsonrpc": "2.0", "id": message.get("id"), "result": verdict}}, ensure_ascii=False))
            return
        if slot not in self.children:
            self.ws.send_text(json.dumps({"type": "res", "id": bridge_id, "message": {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32601, "message": f"unknown slot {slot}"}}}, ensure_ascii=False))
            return
        with self.lock:
            self.next_child_id += 1
            child_id = self.next_child_id
            self.bridge_to_child[child_id] = (bridge_id, message.get("id"))
        self.log.append({"t": round(time.time(), 3), "slot": slot, "method": message.get("method"), "tool": (message.get("params") or {}).get("name")})
        self._child_send(slot, dict(message, id=child_id))


def bridge_rpc(port: int, user: str, slot: str, message: dict, token: str, session_id: str | None = None,
               timeout: float = 90.0) -> tuple[int, dict, Any]:
    """Call the internal MCP endpoint the way a container does."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    status, response_headers, data = v1.raw_http_request(
        "127.0.0.1", port, "POST", f"/internal/mcp/companion/{user}/{slot}",
        headers=headers, body=json.dumps(message).encode("utf-8"), timeout=timeout)
    parsed = json.loads(data) if data else None
    return status, {k.lower(): v for k, v in response_headers}, parsed


def npm_command() -> list[str] | None:
    """``npm`` as an argv list that works without a shell on Windows (``npm`` is a ``.cmd`` there)."""
    node = shutil.which("node")
    if node is None:
        return None
    for name in ("npm", "npm.cmd"):
        found = shutil.which(name)
        if found:
            cli = Path(found).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
            return [node, str(cli)] if cli.exists() else [found]
    return None


def ensure_mcp_packages(tmp: Path, node_modules: str | None) -> tuple[Path | None, str]:
    if node_modules:
        given = Path(node_modules)
        if (given / "@modelcontextprotocol" / "server-filesystem").is_dir():
            return given, f"provided via --mcp-node-modules: {given}"
        return None, f"--mcp-node-modules has no @modelcontextprotocol/server-filesystem: {given}"
    npm = npm_command()
    if npm is None:
        return None, "node/npm not found on PATH and --mcp-node-modules not given"
    target = tmp / "mcp"
    proc = v1.run_cmd([*npm, "install", "--prefix", str(target), "--no-audit", "--no-fund", "--no-package-lock",
                       FILESYSTEM_PKG_PIN, PLAYWRIGHT_MCP_PIN], timeout=900)
    if proc.returncode != 0:
        return None, f"npm install failed ({proc.returncode}): {(proc.stderr or proc.stdout)[-300:]}"
    return target / "node_modules", f"npm install into {target}"


# ---------------------------------------------------------------------------
# DSH container helpers.
# ---------------------------------------------------------------------------

class Handshake:
    def __init__(self, port: int, token: str, cookie: str, boot_s: float | None = None) -> None:
        self.port = port
        self.token = token
        self.cookie = cookie
        self.authority = f"127.0.0.1:{port}"
        self.boot_s = boot_s


def dsh_rpc(hs: Handshake, method: str, args: dict, timeout: float = 60.0) -> tuple[int, Any]:
    body = json.dumps({"type": "client-request", "rpcId": f"owh-{uuid.uuid4().hex[:10]}", "method": method,
                       "payload": {"args": args}}).encode("utf-8")
    status, _, data = v1.raw_http_request(
        "127.0.0.1", hs.port, "POST", f"/api/{method}",
        headers={"Host": hs.authority, "X-Forwarded-Host": hs.authority, "Cookie": hs.cookie,
                 "Content-Type": "application/json"},
        body=body, timeout=timeout)
    try:
        return status, json.loads(data.decode("utf-8"))
    except ValueError:
        return status, data.decode("utf-8", errors="replace")[:500]


def rpc_value(envelope: Any) -> Any:
    result = envelope.get("result") if isinstance(envelope, dict) else None
    if isinstance(result, dict) and result.get("ok") is True:
        return result.get("value")
    return None


def rpc_error(envelope: Any) -> dict | None:
    result = envelope.get("result") if isinstance(envelope, dict) else None
    if isinstance(result, dict) and result.get("ok") is False:
        return result.get("error")
    if isinstance(envelope, dict) and "error" in envelope:
        return envelope.get("error")
    return None


class DshContainer:
    def __init__(self, lab: Lab, tag: str, *, patch: Path | None, env: dict[str, str] | None = None,
                 mounts: list[tuple[str, str, str]] | None = None, volume: str | None = None) -> None:
        self.lab = lab
        self.tag = tag
        self.name = f"{lab.prefix}-{tag}"
        self.patch = patch
        self.env = dict(env or {})
        self.mounts = list(mounts or [])
        self.volume = volume

    def start(self) -> None:
        env = {"DSH_TELEMETRY_MODE": "DISABLED", "DSH_PATCH_FILE": "/etc/openharness/cordis.patch.yml", **self.env}
        if self.patch is None:
            # entrypoint.sh passes --patch only when the file exists
            env["DSH_PATCH_FILE"] = "/etc/openharness/absent.yml"
        cmd = ["docker", "run", "-d", "--name", self.name, "--memory=2g", "--cpus=2", "--pids-limit=256",
               "--add-host", "host.docker.internal:host-gateway", "-p", "127.0.0.1::3080"]
        for key, value in env.items():
            cmd += ["-e", f"{key}={value}"]
        if self.volume:
            cmd += ["-v", f"{self.volume}:/home/node/.dsh"]
        if self.patch is not None:
            cmd += ["-v", f"{self.patch}:/etc/openharness/cordis.patch.yml:ro"]
        for source, target, mode in self.mounts:
            cmd += ["-v", f"{source}:{target}:{mode}"]
        v1.run_cmd([*cmd, self.lab.image], check=True)
        self.started_at = time.perf_counter()

    @property
    def port(self) -> int:
        return v1.get_host_port(self.name, 3080)

    def handshake(self, timeout_s: float = 60.0, token_timeout_s: float = 30.0) -> Handshake:
        v1.wait_for_favicon(self.port, timeout_s=timeout_s)
        token, _ = v1.wait_for_launch_token(self.name, timeout_s=token_timeout_s)
        _, cookie, _ = v1.handshake_cookie(self.port, token, f"127.0.0.1:{self.port}", proto="http")
        return Handshake(self.port, token, cookie, boot_s=round(time.perf_counter() - self.started_at, 2))

    def restart(self) -> Handshake:
        v1.run_cmd(["docker", "stop", self.name], check=True)
        v1.run_cmd(["docker", "start", self.name], check=True)
        self.started_at = time.perf_counter()
        return self.handshake()

    def rpc(self, hs: Handshake, method: str, args: dict, timeout: float = 60.0) -> tuple[int, Any]:
        return dsh_rpc(hs, method, args, timeout=timeout)

    def exec(self, *cmd: str, timeout: int = 90) -> subprocess.CompletedProcess:
        return v1.run_cmd(["docker", "exec", self.name, *cmd], timeout=timeout)

    def logs(self, tail: int = 400) -> str:
        proc = v1.run_cmd(["docker", "logs", "--tail", str(tail), self.name])
        return f"{proc.stdout}\n{proc.stderr}"

    def remove(self) -> None:
        v1.docker_rm_force(self.name)


class MuxClient:
    """Client of ``/api/remote.mux`` (dsh-api-gateway ``stream-protocol``): open/item/end/cancel."""

    def __init__(self, hs: Handshake, *, auto_pong: bool = True) -> None:
        self.ws = WsClient("127.0.0.1", hs.port, WS_PATH,
                           {"Cookie": hs.cookie, "X-Forwarded-Host": hs.authority, "X-Forwarded-Proto": "http"},
                           auto_pong=auto_pong)

    def _send(self, **frame: Any) -> None:
        self.ws.send_text(json.dumps(frame))

    def open(self, stream_id: str, endpoint: str, args: dict | None = None) -> None:
        self._send(type="open", streamId=stream_id, endpoint=endpoint, payload={"args": args or {}})

    def item(self, stream_id: str, value: Any) -> None:
        self._send(type="item", streamId=stream_id, value=value)

    def end(self, stream_id: str) -> None:
        self._send(type="end", streamId=stream_id)

    def cancel(self, stream_id: str) -> None:
        self._send(type="cancel", streamId=stream_id)

    def recv(self, timeout: float = 10.0) -> dict | None:
        item = self.ws.recv(timeout)
        if item is None:
            return None
        kind, payload = item
        if kind != "data":
            return {"type": f"<{kind}>", "detail": payload}
        return json.loads(payload[1])

    def wait_control(self, timeout: float) -> dict | None:
        """Next socket-level event (close/eof); frames of logical streams are dropped meanwhile."""
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            frame = self.recv(max(0.05, deadline - time.perf_counter()))
            if frame is not None and frame["type"].startswith("<"):
                return frame
        return None

    def frames(self, stream_id: str, *, until, timeout: float) -> list[dict]:
        """Collect ``item`` frames of ``stream_id`` until ``until(frame)`` holds; error/end frames are kept."""
        collected: list[dict] = []
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            frame = self.recv(max(0.05, deadline - time.perf_counter()))
            if frame is None or frame.get("streamId") != stream_id:
                continue
            collected.append(frame)
            if frame.get("type") in ("error", "end") or until(frame.get("value")):
                break
        return collected

    def close(self) -> None:
        self.ws.close()


def mcp_fleet(hs: Handshake) -> Any:
    """First complete snapshot of ``mcpManager/watch`` (the manager's configured + registered servers)."""
    mux = MuxClient(hs)
    try:
        stream_id = f"fleet-{uuid.uuid4().hex[:6]}"
        mux.open(stream_id, "mcpManager/watch")
        frames = mux.frames(stream_id, until=lambda value: isinstance(value, list), timeout=15.0)
        for frame in frames:
            if frame.get("type") == "item":
                return frame.get("value")
            if frame.get("type") == "error":
                return {"error": frame.get("error")}
        return None
    finally:
        mux.close()


def server_names(fleet: Any) -> list[str]:
    if not isinstance(fleet, list):
        return []
    return sorted(str(entry.get("name")) for entry in fleet if isinstance(entry, dict))


def create_session(c: DshContainer, hs: Handshake, cwd: str = SESSION_CWD) -> str:
    _, envelope = c.rpc(hs, "session/create", {"request": {"cwd": cwd}})
    value = rpc_value(envelope)
    if not isinstance(value, dict) or "sessionId" not in value:
        raise RuntimeError(f"session/create failed: HTTP envelope {short(envelope)}")
    return value["sessionId"]


def send_prompt(c: DshContainer, hs: Handshake, session_id: str, text: str) -> dict:
    _, envelope = c.rpc(hs, "session/prompt", {"request": {
        "requestId": uuid.uuid4().hex, "sessionId": session_id, "mode": "queue",
        "content": [{"type": "text", "text": text}]}})
    return envelope


def wait_session(c: DshContainer, hs: Handshake, session_id: str, timeout_ms: int = 120000) -> Any:
    _, envelope = c.rpc(hs, "session/wait", {"request": {"sessionId": session_id, "timeoutMs": timeout_ms}},
                        timeout=timeout_ms / 1000 + 20)
    return envelope


def session_records(c: DshContainer, hs: Handshake, session_id: str, max_messages: int = 400) -> list:
    _, envelope = c.rpc(hs, "session/events", {"request": {
        "address": {"kind": "session", "sessionId": session_id}, "maxMessages": max_messages}}, timeout=60)
    value = rpc_value(envelope)
    if isinstance(value, dict):
        return value.get("records") or []
    return value if isinstance(value, list) else []


def session_running(c: DshContainer, hs: Handshake, session_id: str) -> dict | None:
    """``running`` as ``session/list`` reports it for one session: the answer the idle-time Reaper will read."""
    _, envelope = c.rpc(hs, "session/list", {"_request": {}})
    value = rpc_value(envelope)
    items = value.get("items") if isinstance(value, dict) else None
    if not isinstance(items, list):
        return None
    hit = next((item for item in items if isinstance(item, dict) and item.get("sessionId") == session_id), None)
    return {"found": hit is not None, "running": hit.get("running") if hit else None}


def turn_finished(records: list) -> bool:
    return any(event_type(item) == "turn/end" for item in records)


def event_type(item: Any) -> str | None:
    event = item.get("event", item) if isinstance(item, dict) else {}
    return event.get("type") if isinstance(event, dict) else None


def run_turn(c: DshContainer, hs: Handshake, session_id: str, marker: str, timeout_ms: int = 120000,
             on_poll: Any = None) -> dict:
    """One user prompt → the agent's requests, the final state and the durable events of this turn alone.

    ``session/wait`` can report an idle Session in the instant between the prompt's acceptance and the
    Agent picking it up, so completion is judged on this turn's own ``turn/end`` event. With ``on_poll``
    the turn is watched in short slices and the callback runs after each one, which is how a probe reads
    other endpoints while the turn is still running.
    """
    started = time.perf_counter()
    seen = len(session_records(c, hs, session_id))
    ack = send_prompt(c, hs, session_id, f"{marker} 请照做。")
    deadline = started + timeout_ms / 1000
    state_envelope: Any = None
    records: list = []
    if not (isinstance(rpc_value(ack), dict) and rpc_value(ack).get("accepted") is True):
        state_envelope = {"not_accepted": ack}
    else:
        while time.perf_counter() < deadline:
            remaining_ms = max(1000, int((deadline - time.perf_counter()) * 1000))
            state_envelope = wait_session(c, hs, session_id, timeout_ms=min(remaining_ms, 15000 if on_poll is None else 1000))
            records = session_records(c, hs, session_id)[seen:]
            if on_poll is not None:
                on_poll()
            if turn_finished(records):
                break
            if not any(event_type(item) == "turn/start" for item in records) and time.perf_counter() - started > 20:
                break  # the Agent never picked the prompt up
            time.sleep(0.25)
    return {
        "prompt_envelope": short(ack, 300),
        "state": short(rpc_value(state_envelope) if rpc_value(state_envelope) is not None else state_envelope, 900),
        "elapsed_s": round(time.perf_counter() - started, 2),
        "records": records,
    }


def llm_request_view(record: dict) -> dict:
    """The parts of a stub request that tell auxiliary calls apart from agent-loop calls."""
    return {"seq": record.get("seq"), "n_messages": record.get("n_messages"), "tool_count": record.get("tool_count"),
            "roles": (record.get("roles") or [])[-3:], "markers": record.get("markers"), "last_user_text": record.get("last_user_text")}


def turn_summary(turn: dict, stub: LlmStub, marker: str) -> dict:
    records = turn["records"]
    agent = stub.agent_requests(marker)
    return {
        "elapsed_s": turn["elapsed_s"],
        "prompt_envelope": turn["prompt_envelope"],
        "state": turn["state"],
        "agent_requests": len(agent),
        "aux_requests": len(stub.aux_requests(marker)),
        "request_roles": [r["roles"][-3:] for r in agent],
        "tools_in_first_request": agent[0]["tools"] if agent else [],
        "event_types": event_types(records),
        "usage": find_usage(records),
        "failures": find_failures(records),
    }


def patch_text(*sections: dict) -> str:
    """A cordis patch as JSON: JSON is valid YAML, and it keeps the probe free of a YAML emitter."""
    return "# generated by scripts/verify_v2_contracts.py (JSON is a subset of YAML)\n" + json.dumps(list(sections), ensure_ascii=False, indent=1) + "\n"


def llm_section(base_url: str) -> dict:
    return {"id": "llm-pi-ai", "config": {"providers": {"owh-lan": {
        "displayName": "OWH Probe LLM", "api": "openai-completions", "baseURL": base_url,
        "apiKeyEnv": "OPENHARNESS_LLM_SUBKEY",
        "models": [{"id": "owh-ok", "name": "OWH Probe Model", "contextWindow": 65536, "maxTokens": 8192}]}}}}


DEFAULT_MODEL = {"id": "agent-default-model", "config": {"provider": "owh-lan", "model": "owh-ok"}}
# (danger-full-access, never) is a built-in permission preset, so no `permission` row is needed (PIT-009).
UNATTENDED = [{"id": "sandbox-policy", "config": {"mode": "danger-full-access"}}, {"id": "approval", "config": {"policy": "never"}}]
LLM_ENV = {"OPENHARNESS_LLM_SUBKEY": "sk-owh-probe-not-a-real-key"}


def write_patch(lab: Lab, name: str, *sections: dict) -> Path:
    path = lab.tmp / f"{name}.yml"
    path.write_text(patch_text(*sections), encoding="utf-8", newline="\n")
    return path


# ---------------------------------------------------------------------------
# Lab: shared fixtures.
# ---------------------------------------------------------------------------

class Lab:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.image = args.image
        self.prefix = NAME_PREFIX
        self.tmp = Path(tempfile.mkdtemp(prefix="owh-v2-"))
        self.containers: list[DshContainer] = []
        self.volumes: list[str] = []
        self.extra_containers: list[str] = []
        self.llm = LlmStub(args.bind)
        self.meter: MeterProxy | None = None
        self.bridge: CompanionBridge | None = None
        self.shim: CompanionShim | None = None
        self.shim_user = ""
        self.mcp_node_modules: Path | None = None
        self.mcp_note = ""
        self.secret = os.urandom(32)
        self.facts: dict[str, dict] = {}

    def facts_for(self, name: str) -> dict:
        """Facts collected so far for ``name``; kept even when the probe then fails."""
        return self.facts.setdefault(name, {})

    def host_url(self, port: int) -> str:
        return f"http://host.docker.internal:{port}"

    def container(self, tag: str, **kwargs) -> DshContainer:
        container = DshContainer(self, tag, **kwargs)
        self.containers.append(container)
        return container

    def volume(self, tag: str) -> str:
        name = f"{self.prefix}-{tag}"
        self.volumes.append(name)
        return name

    def meter_proxy(self) -> MeterProxy:
        if self.meter is None:
            self.meter = MeterProxy(self.args.bind, self.llm)
            self.meter.start()
        return self.meter

    def ensure_companion(self, *, with_browser: bool = False, user: str = "probe") -> tuple[CompanionBridge, CompanionShim]:
        """Start the bridge and one companion shell bound to ``user`` (its WSS URL carries the user's token)."""
        if self.mcp_node_modules is None and not self.mcp_note:
            self.mcp_node_modules, self.mcp_note = ensure_mcp_packages(self.tmp, self.args.mcp_node_modules)
        if self.bridge is None:
            self.bridge = CompanionBridge(self.args.bind, self.secret)
            self.bridge.start()
        needed = {"fs", "browser"} if with_browser else {"fs"}
        if self.shim is None or self.shim_user != user or not needed <= set(self.shim.slots):
            if self.shim is not None:
                self.shim.stop()
            root = self.tmp / "companion-root"
            (root / "owh-probe").mkdir(parents=True, exist_ok=True)
            slots = self.mcp_slots(root, with_browser=with_browser)
            self.shim = CompanionShim(self.bridge.ws_url(user), self.args.bind, self.bridge.port, slots, root)
            self.shim.start()
            self.shim_user = user
        return self.bridge, self.shim

    def mcp_slots(self, root: Path, *, with_browser: bool) -> dict[str, list[str]]:
        node = shutil.which("node")
        modules = self.mcp_node_modules
        slots: dict[str, list[str]] = {}
        if node and modules:
            filesystem = modules / "@modelcontextprotocol" / "server-filesystem" / "dist" / "index.js"
            if filesystem.exists():
                slots["fs"] = [node, str(filesystem), str(root)]
            if with_browser:
                cli = modules / "@playwright" / "mcp" / "cli.js"
                if cli.exists():
                    output_dir = self.tmp / "playwright-output"
                    output_dir.mkdir(exist_ok=True)
                    slots["browser"] = [node, str(cli), *self.args.playwright_args.split(), "--output-dir", str(output_dir)]
        return slots

    def start(self) -> None:
        self.llm.start()
        self.cleanup(leftovers=True)

    @staticmethod
    def _rm(name: str) -> None:
        # ``-v`` reclaims the anonymous volume the image's ``VOLUME /home/node/.dsh`` creates
        # for every container that runs without a personal volume (PIT-017).
        v1.run_cmd(["docker", "rm", "-f", "-v", name], timeout=30)

    def cleanup(self, *, leftovers: bool = False) -> None:
        if self.shim is not None:
            self.shim.stop()
            self.shim = None
        if self.bridge is not None:
            self.bridge.stop()
            self.bridge = None
        for container in self.containers:
            self._rm(container.name)
        for name in self.extra_containers:
            self._rm(name)
        for volume in self.volumes:
            v1.docker_vol_rm(volume)
        self.containers, self.extra_containers, self.volumes = [], [], []
        v1.docker_net_rm(f"{self.prefix}-net")
        if leftovers:
            listing = v1.run_cmd(["docker", "ps", "-aq", "--filter", f"name=^{self.prefix}-"]).stdout.split()
            for container_id in listing:
                self._rm(container_id)
            v1.docker_vol_rm(*[v for v in v1.run_cmd(["docker", "volume", "ls", "-q", "--filter", f"name=^{self.prefix}-"]).stdout.split() if v])

    def shutdown(self) -> None:
        self.cleanup()
        if self.meter is not None:
            self.meter.stop()
        self.llm.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


def ensure_image(image: str, fallback: str | None = None) -> tuple[str, str]:
    if v1.run_cmd(["docker", "image", "inspect", image]).returncode == 0:
        return image, "present locally"
    pull = v1.run_cmd(["docker", "pull", image], timeout=300)
    if pull.returncode == 0:
        return image, "pulled"
    if fallback and v1.run_cmd(["docker", "image", "inspect", fallback]).returncode == 0:
        return fallback, f"pull failed ({(pull.stderr or pull.stdout)[-160:]}); fell back to the local {fallback}"
    raise RuntimeError(f"image {image} is neither present nor pullable")


# ---------------------------------------------------------------------------
# P2-1: personal-volume MCP versus --patch.
# ---------------------------------------------------------------------------

PERSONAL_SERVER = {"transport": "streamable-http", "url": "http://127.0.0.1:9/mcp"}


def settings_write(c: DshContainer, hs: Handshake, servers: dict) -> dict:
    _, envelope = c.rpc(hs, "settings/update", {"ns": "mcp-manager", "patch": {"servers": servers}})
    error = rpc_error(envelope)
    value = rpc_value(envelope)
    # the answer is the namespace view as settings/describe would print it, so the servers sit under "value"
    resolved = value.get("value") if isinstance(value, dict) and isinstance(value.get("value"), dict) else {}
    return {
        "ok": error is None and value is not None,
        "error": short(error, 500) if error else None,
        "servers_after": sorted(resolved.get("servers") or {}) if isinstance(resolved.get("servers"), dict) else None,
    }


def mcp_namespace(c: DshContainer, hs: Handshake) -> dict:
    _, envelope = c.rpc(hs, "settings/describe", {})  # the endpoint takes no arguments
    value = rpc_value(envelope)
    if not isinstance(value, dict):
        return {"error": short(envelope, 400)}
    entry = next((n for n in value.get("namespaces") or [] if n.get("ns") == "mcp-manager"), {})
    servers = entry.get("value", {}).get("servers") if isinstance(entry.get("value"), dict) else None
    return {
        "writable": value.get("writable"),
        "hasDocument": value.get("hasDocument"),
        "namespaces": [n.get("ns") for n in value.get("namespaces") or []],
        "mcp-manager": {
            "keys": sorted(entry),
            "effective_servers": sorted(servers) if isinstance(servers, dict) else servers,
            "base_servers": sorted((entry.get("base") or {}).get("servers") or {}) if isinstance(entry.get("base"), dict) else None,
            "user_section": short(entry.get("user"), 400),
        },
    }


# Every key ``settings/describe`` documents for a namespace (its remote-client schema): none says "overridden".
DESCRIBE_NAMESPACE_KEYS = {"autoGenerate", "ns", "schema", "value", "base", "user", "applies", "secrets", "revision"}


def mcp_settings_pages(c: DshContainer) -> dict:
    """The first-party settings pages of the web profile, and whether any of them is about MCP servers."""
    proc = c.exec("sh", "-c", "grep -o \"'@deepseek-ai/dsh-client-ui-settings-[a-z-]*'\" /app/node_modules/@deepseek-ai/dsh-web-app/cordis.patch.yml | sort -u; "
                  "ls /app/node_modules/@deepseek-ai | grep -i 'client-ui.*mcp\\|mcp.*client-ui'")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    rows = sorted({ln.strip("'") for ln in lines if ln.startswith("'@")})
    return {"settings_page_rows": rows, "page_rows_mentioning_mcp": [r for r in rows if "mcp" in r],
            "client_ui_packages_mentioning_mcp": [ln for ln in lines if not ln.startswith("'@")]}


def volume_profile_files(c: DshContainer) -> dict:
    listing = c.exec("sh", "-c", "ls -la /home/node/.dsh /home/node/.dsh/profiles /home/node/.dsh/profiles/web 2>&1").stdout
    patch = c.exec("sh", "-c", f"cat {PROFILE_PATCH} 2>&1").stdout
    home_patch = c.exec("sh", "-c", "ls -la /home/node/.dsh/cordis.patch.yml 2>&1").stdout.strip()
    redacted = re.sub(r"Bearer\s+\S+", "Bearer <redacted>", patch)  # whatever a write persisted, tokens stay out of the report
    return {"listing": listing.strip()[-1800:], "profile_patch": redacted.strip()[-2400:], "home_patch": home_patch}


def dump_config_layers(c: DshContainer) -> dict:
    """The row ``mcp-manager`` as ``--dump-config`` prints it, with the comment naming its patch layers."""
    proc = c.exec("sh", "-c", "node /app/lib/bin.js web --patch /etc/openharness/cordis.patch.yml --dump-config 2>&1 || node /app/lib/bin.js web --dump-config 2>&1")
    lines = proc.stdout.splitlines()
    block: list[str] = []
    for index, line in enumerate(lines):
        if line.strip() == "- id: mcp-manager":
            block = [ln for ln in lines[max(0, index - 1): index + 12]]
    return {"rc": proc.returncode, "mcp_manager_row": block}


def probe_p2_1(lab: Lab) -> dict:
    facts = lab.facts_for("P2-1")
    must: dict = {}
    volume = lab.volume("p21-vol")
    bridge, _ = lab.ensure_companion(user="p21")
    token = bridge.token("p21")

    # (a) no --patch: what the Settings UI write puts on the personal volume
    first = lab.container("p21-a", patch=None, volume=volume)
    first.start()
    hs = first.handshake()
    facts["a_describe_before"] = mcp_namespace(first, hs)
    facts["a_fleet_before"] = short(mcp_fleet(hs), 500)
    facts["a_write_personal"] = settings_write(first, hs, {"my-personal": dict(PERSONAL_SERVER)})
    facts["a_files_after_write"] = volume_profile_files(first)
    facts["a_fleet_after"] = short(mcp_fleet(hs), 900)
    hs = first.restart()
    facts["a_fleet_after_restart"] = short(mcp_fleet(hs), 900)
    facts["a_describe_after_restart"] = mcp_namespace(first, hs)
    must["a_personal_server_persists_on_the_personal_volume_across_restart"] = "my-personal" in server_names(facts["a_fleet_after_restart"])
    # who could issue such a write: the first-party pages the web profile ships
    facts["first_party_mcp_settings_pages"] = mcp_settings_pages(first)
    must["the_web_profile_ships_no_first_party_mcp_settings_page"] = (
        not facts["first_party_mcp_settings_pages"]["page_rows_mentioning_mcp"]
        and not facts["first_party_mcp_settings_pages"]["client_ui_packages_mentioning_mcp"])

    # (b) the same volume started with the phase-1 style --patch that owns mcp-manager.config.servers
    platform = {"corp-kb": {"transport": "streamable-http", "url": bridge.url("p21", "fs"),
                            "headers": {"Authorization": f"Bearer {token}"}}}
    patch_b = write_patch(lab, "p21-b", llm_section(lab.host_url(lab.llm.port)), DEFAULT_MODEL, {"id": "mcp-manager", "config": {"servers": platform}}, *UNATTENDED)
    second = lab.container("p21-b", patch=patch_b, env=dict(LLM_ENV, OPENHARNESS_COMPANION_TOKEN=token), volume=volume)
    second.start()
    hs_b = second.handshake()
    facts["b_fleet"] = short(mcp_fleet(hs_b), 1200)
    facts["b_describe"] = mcp_namespace(second, hs_b)
    facts["b_write_personal"] = settings_write(second, hs_b, {"my-personal-2": dict(PERSONAL_SERVER)})
    facts["b_dump_config"] = dump_config_layers(second)
    facts["b_fleet_after_write_attempt"] = short(mcp_fleet(hs_b), 1200)
    facts["patch_outranks_profile_layer"] = server_names(facts["b_fleet"]) == ["corp-kb"]
    facts["settings_write_refused_when_overlay_owns_the_entry"] = not facts["b_write_personal"]["ok"]
    facts["b_describe_announces_no_override"] = set(facts["b_describe"]["mcp-manager"]["keys"]) <= DESCRIBE_NAMESPACE_KEYS

    # (c) design candidate: platform + companion servers as static dsh-mcp-client rows; mcp-manager left to the person
    patch_c = write_patch(lab, "p21-c", llm_section(lab.host_url(lab.llm.port)), DEFAULT_MODEL,
                          {"insert": [{"id": "mcp-corp-kb", "name": "@deepseek-ai/dsh-mcp-client",
                                       "config": {"serverName": "corp-kb", **platform["corp-kb"]}}]}, *UNATTENDED)
    third = lab.container("p21-c", patch=patch_c, env=dict(LLM_ENV, OPENHARNESS_COMPANION_TOKEN=token), volume=volume)
    third.start()
    hs = third.handshake()
    facts["c_fleet"] = short(mcp_fleet(hs), 1200)
    session_id = create_session(third, hs)
    marker = "OWH_P2_1_TOOLS"
    lab.llm.reset("ok")
    turn = run_turn(third, hs, session_id, marker)
    tools = turn_summary(turn, lab.llm, marker)["tools_in_first_request"]
    facts["c_tools_seen_by_the_model"] = [t for t in tools if t.startswith("mcp__")]
    facts["c_static_row_tools_visible"] = any(t.startswith("mcp__corp-kb__") for t in tools)
    facts["c_write_personal"] = settings_write(third, hs, {"my-personal-2": dict(PERSONAL_SERVER)})
    facts["c_write_colliding_name"] = settings_write(third, hs, {"corp-kb": dict(PERSONAL_SERVER)})
    time.sleep(1.0)
    facts["c_fleet_after_writes"] = short(mcp_fleet(hs), 1500)
    hs = third.restart()
    facts["c_fleet_after_restart"] = short(mcp_fleet(hs), 1500)
    must["c_settings_write_succeeds_when_the_overlay_does_not_own_mcp_manager"] = bool(facts["c_write_personal"]["ok"])
    must["c_static_row_tools_reach_the_model"] = facts["c_static_row_tools_visible"]
    must["c_personal_servers_survive_restart"] = "my-personal" in server_names(facts["c_fleet_after_restart"])

    # (d) a save that equals the overlay's own values is not refused: it rewrites the person's stored rows
    facts["d_stored_rows_before"] = [ln.strip() for ln in volume_profile_files(second)["profile_patch"].splitlines() if "my-personal" in ln]
    facts["d_write_equal_to_the_overlay"] = settings_write(second, hs_b, platform)
    time.sleep(1.0)
    facts["d_profile_patch_after"] = volume_profile_files(second)["profile_patch"][-900:]
    names_after = ["<no snapshot>"]
    for _ in range(40):  # the container without an overlay reloads the edited file
        names_after = server_names(mcp_fleet(hs))
        if names_after == ["corp-kb"]:
            break
        time.sleep(0.25)
    facts["d_fleet_without_overlay_after"] = names_after
    must["d_a_save_equal_to_the_overlay_is_accepted"] = bool(facts["d_write_equal_to_the_overlay"]["ok"])
    must["d_that_save_replaces_the_persons_stored_servers_with_the_overlay_values"] = (
        bool(facts["d_stored_rows_before"]) and "my-personal" not in facts["d_profile_patch_after"]
        and "corp-kb" in facts["d_profile_patch_after"] and names_after == ["corp-kb"])
    return {"facts": facts, "must_hold": must, "pass": all(must.values())}


# ---------------------------------------------------------------------------
# P2-2: terminal controller over /api/remote.mux.
# ---------------------------------------------------------------------------

def probe_p2_2(lab: Lab) -> dict:
    facts = lab.facts_for("P2-2")
    must: dict = {}
    c = lab.container("p22", patch=None)
    c.start()
    hs = c.handshake()
    session_id = create_session(c, hs)
    other_session = create_session(c, hs)

    def call(method: str, args: dict) -> dict:
        _, envelope = c.rpc(hs, method, args)
        error = rpc_error(envelope)
        return {"ok": error is None, "value": short(rpc_value(envelope), 700) if error is None else None,
                "error": short(error, 400) if error else None}

    def is_frame(kind: str):
        return lambda value: isinstance(value, dict) and value.get("type") == kind

    facts["environment"] = call("terminal/environment", {"agentId": session_id})
    facts["shells"] = call("terminal/shells", {"agentId": session_id})
    facts["list_empty"] = call("terminal/list", {"sessionId": session_id})
    facts["create"] = call("terminal/create", {"agentId": session_id, "request": {"id": "t1", "cols": 120, "rows": 30}})
    facts["create_is_idempotent"] = call("terminal/create", {"agentId": session_id, "request": {"id": "t1", "cols": 120, "rows": 30}})
    facts["rename"] = call("terminal/rename", {"agentId": session_id, "id": "t1", "title": "owh probe"})

    # ownership fences
    facts["unknown_session"] = call("terminal/environment", {"agentId": "owh-no-such-session"})
    facts["cross_session_rename"] = call("terminal/rename", {"agentId": other_session, "id": "t1", "title": "hijack"})
    facts["invalid_id"] = call("terminal/create", {"agentId": session_id, "request": {"id": "bad id!", "cols": 80, "rows": 24}})

    mux = MuxClient(hs)
    output: list[str] = []

    def output_text(frame: dict) -> str:
        value = frame.get("value")
        if frame.get("type") == "item" and isinstance(value, dict) and value.get("type") == "output":
            return str(value.get("data", ""))
        return ""

    def drain(seconds: float) -> None:
        """Keep collecting output frames of the attachment for ``seconds``."""
        for frame in mux.frames("att", until=lambda value: False, timeout=seconds):
            output.append(output_text(frame))

    def write(sequence: int, data: str, settle: float = 2.5) -> list[dict]:
        """Send one input command, wait for its ack, then let the PTY settle."""
        mux.item("att", {"type": "write", "sequence": sequence, "data": data})
        frames = mux.frames("att", until=is_frame("ack"), timeout=10.0)
        for frame in frames:
            output.append(output_text(frame))
        drain(settle)
        return [frame["value"] for frame in frames if is_frame("ack")(frame.get("value"))]

    mux.open("att", "terminal/attach", {"agentId": session_id, "id": "t1"})
    opening = mux.frames("att", until=is_frame("snapshot"), timeout=15.0)
    snapshot = next((f["value"] for f in opening if is_frame("snapshot")(f.get("value"))), None)
    facts["attach_snapshot"] = short(snapshot, 900)
    must["attach_opens_with_a_full_screen_snapshot"] = (
        isinstance(snapshot, dict) and snapshot.get("writable") is True and bool(snapshot.get("screen")))
    drain(1.5)
    facts["write_ack"] = write(1, "echo OWH_P2_2_$((6*7))\r")
    must["write_round_trip_reaches_the_pty"] = "OWH_P2_2_42" in "".join(output)
    mux.item("att", {"type": "resize", "sequence": 2, "cols": 100, "rows": 40})
    facts["resize_ack"] = [f["value"] for f in mux.frames("att", until=is_frame("ack"), timeout=10.0)
                           if is_frame("ack")(f.get("value"))]

    output.clear()
    write(3, "id -u; echo OWH_P2_2_UID_END\r")
    screen = "".join(output)
    facts["shell_identity_screen"] = re.sub(r"\s+", " ", screen)[-220:]
    must["terminal_runs_as_the_container_system_user"] = "OWH_P2_2_UID_END" in screen and re.search(r"\b1000\b", screen) is not None

    # heartbeat: the Host pings every 2s and drops a silent peer after two intervals
    pings_before = mux.ws.conn.pings_received
    time.sleep(6.0)
    pings_during_idle = mux.ws.conn.pings_received - pings_before
    output.clear()
    write(4, "echo OWH_P2_2_ALIVE\r")
    must["idle_socket_survives_two_heartbeat_intervals_when_ponging"] = "OWH_P2_2_ALIVE" in "".join(output)
    facts["pings_during_a_6s_idle_window"] = pings_during_idle

    # fences on the stream side
    mux.open("att2", "terminal/attach", {"agentId": other_session, "id": "t1"})
    facts["cross_session_attach"] = short(mux.frames("att2", until=lambda value: False, timeout=8.0), 400)
    must["attach_is_scoped_to_the_owning_session"] = any(f.get("type") == "error" for f in facts["cross_session_attach"])

    facts["close"] = call("terminal/close", {"agentId": session_id, "id": "t1"})
    facts["attachment_after_close"] = short(mux.frames("att", until=lambda value: False, timeout=3.0), 500)
    mux.open("att3", "terminal/attach", {"agentId": session_id, "id": "t1"})
    facts["attach_after_close"] = short(mux.frames("att3", until=lambda value: False, timeout=6.0), 400)
    facts["recreate_closed_identity"] = call("terminal/create", {"agentId": session_id, "request": {"id": "t1", "cols": 80, "rows": 24}})
    must["closed_identity_cannot_be_reattached_or_recreated"] = (
        facts["recreate_closed_identity"]["ok"] is False and any(f.get("type") == "error" for f in facts["attach_after_close"]))

    quota = [call("terminal/create", {"agentId": session_id, "request": {"id": f"q{index}", "cols": 80, "rows": 24}})
             for index in range(2, 12)]
    created = sum(1 for q in quota if q["ok"])
    refusal = next((q["error"] for q in quota if not q["ok"]), None)
    facts["quota"] = {"created_before_the_first_refusal": created, "first_refusal": refusal}
    must["ninth_terminal_is_refused_with_terminal_limit_reached"] = (
        created == 8 and refusal is not None and "terminal/limit-reached" in json.dumps(refusal))

    # mux protocol fences
    mux.open("live", "terminal/attach", {"agentId": session_id, "id": "q2"})
    mux.frames("live", until=is_frame("snapshot"), timeout=10.0)
    mux.end("live")
    mux.item("live", {"type": "write", "sequence": 1, "data": "late\r"})
    facts["uplink_after_end"] = short(mux.frames("live", until=lambda value: False, timeout=4.0), 400)
    must["uplink_item_after_end_fails_only_that_stream"] = any(
        f.get("type") == "error" and "gateway/protocol" in json.dumps(f) for f in facts["uplink_after_end"])
    mux.open("dup", "terminal/watch", {"sessionId": session_id})
    mux.frames("dup", until=lambda value: isinstance(value, list), timeout=8.0)
    mux.open("dup", "terminal/watch", {"sessionId": session_id})
    outcome = mux.wait_control(6.0)
    facts["duplicate_open"] = outcome
    must["duplicate_open_closes_the_socket"] = outcome is not None and outcome["type"] in ("<close>", "<eof>")
    mux.close()

    silent = MuxClient(hs, auto_pong=False)
    silent.open("idle", "terminal/watch", {"sessionId": session_id})
    started = time.perf_counter()
    gone = silent.wait_control(15.0)
    facts["silent_peer"] = {"outcome": gone, "closed_after_s": round(time.perf_counter() - started, 2),
                            "pings_before_the_drop": silent.ws.conn.pings_received if silent.ws.conn else None}
    must["silent_peer_is_dropped_within_two_heartbeat_intervals"] = (
        gone is not None and gone["type"] in ("<close>", "<eof>") and facts["silent_peer"]["closed_after_s"] < 8)
    silent.close()
    return {"facts": facts, "must_hold": must, "pass": all(must.values())}


# ---------------------------------------------------------------------------
# P2-3: volume and host space collection without blocking.
# ---------------------------------------------------------------------------

FILL_FILES_JS = (
    "const fs=require('fs'),path=require('path');"
    "const [dir,count,size]=process.argv.slice(1);"
    "fs.mkdirSync(dir,{recursive:true});"
    "const buf=Buffer.alloc(Number(size));"
    "for(let i=0;i<Number(count);i++){fs.writeFileSync(path.join(dir,'f'+i+'.bin'),buf);}"
    "console.log('files='+Number(count)+' bytes='+Number(size));"
)

STATVFS_PY = (
    "import os,time,json,sys;p=sys.argv[1];t0=time.perf_counter()\n"
    "for _ in range(1000): os.statvfs(p)\n"
    "s=os.statvfs(p);u=s.f_frsize;total=s.f_blocks*u\n"
    "print(json.dumps({'path':p,'total_gib':round(total/1024**3,2),'free_gib':round(s.f_bavail*u/1024**3,2),"
    "'used_pct':round((total-s.f_bfree*u)/total*100,2),'per_call_us':round((time.perf_counter()-t0)*1000,1),'frsize':u}))"
)


def timed_get(port: int, path: str, timeout: float = 120.0) -> dict:
    started = time.perf_counter()
    try:
        status, _, data = v1.raw_http_request("127.0.0.1", port, "GET", path, timeout=timeout)
    except (TimeoutError, OSError) as exc:
        return {"status": None, "ms": None, "error": str(exc)[:200]}
    try:
        body = json.loads(data) if data else None
    except ValueError:
        body = data.decode("utf-8", errors="replace")[:300]
    return {"status": status, "ms": round((time.perf_counter() - started) * 1000, 1), "body": body}


STATFS_DU_JS = (
    "const fs=require('fs'),path=require('path');"
    "const root='/home/node/.dsh';const t0=Date.now();"
    "let bytes=0,files=0;const stack=[root];"
    "while(stack.length){const dir=stack.pop();"
    "for(const e of fs.readdirSync(dir,{withFileTypes:true})){const p=path.join(dir,e.name);"
    "if(e.isDirectory())stack.push(p);else if(e.isFile()){files++;bytes+=fs.statSync(p).size;}}}"
    "const s=fs.statfsSync(root);"
    "console.log(JSON.stringify({bytes,files,walk_ms:Date.now()-t0,total_bytes:s.blocks*s.bsize,"
    "free_bytes:s.bavail*s.bsize,bsize:s.bsize}));"
)


def docker_logs_text(raw: bytes) -> str:
    """Strip the 8-byte stream headers of ``GET /containers/{id}/logs`` when the container has no TTY."""
    parts: list[bytes] = []
    offset = 0
    while offset + 8 <= len(raw):
        size = struct.unpack("!I", raw[offset + 4:offset + 8])[0]
        parts.append(raw[offset + 8:offset + 8 + size])
        offset += 8 + size
    return b"".join(parts).decode("utf-8", errors="replace").strip()


def proxy_container(lab: Lab, tag: str, image: str, extra_env: dict) -> int:
    """Start one docker-socket-proxy on the locked switches plus ``extra_env`` and return its port."""
    name = f"{lab.prefix}-{tag}"
    lab.extra_containers.append(name)
    env_args: list[str] = []
    for key, value in {**PROXY_ENV, **extra_env}.items():
        env_args += ["-e", f"{key}={value}"]
    v1.run_cmd(["docker", "run", "-d", "--name", name, *env_args, "-p", "127.0.0.1::2375",
                "-v", "/var/run/docker.sock:/var/run/docker.sock:ro", image], check=True)
    port = v1.get_host_port(name, 2375)
    for _ in range(50):
        try:
            status, _, _ = v1.raw_http_request("127.0.0.1", port, "GET", "/_ping", timeout=2.0)
            if status == 200:
                return port
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError("docker-socket-proxy did not answer /_ping")


def size_helper(port: int, image: str, volume: str, name: str) -> dict:
    """Measure one volume from a throwaway read-only container: create → start → wait → logs → remove.

    Every call is a plain container operation the locked switches already grant; ``exec`` stays off.
    """
    started = time.perf_counter()
    config = {
        "Image": image,
        "Entrypoint": ["node", "-e", STATFS_DU_JS],
        "Labels": {"openharness.probe": "p2-3"},
        "HostConfig": {
            "Binds": [f"{volume}:/home/node/.dsh:ro"], "NetworkMode": "none", "ReadonlyRootfs": True,
            "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"], "Memory": 268435456, "PidsLimit": 64,
        },
    }

    def call(method: str, path: str, body: bytes | None = None, timeout: float = 200.0) -> tuple[int, bytes]:
        headers = {"Content-Type": "application/json"} if body is not None else None
        status, _, data = v1.raw_http_request("127.0.0.1", port, method, path, headers=headers, body=body, timeout=timeout)
        return status, data

    status, data = call("POST", f"/containers/create?name={name}", json.dumps(config).encode("utf-8"))
    if status != 201:
        return {"error": f"create returned {status}: {data[:300]!r}"}
    container_id = json.loads(data)["Id"]
    steps: dict[str, int] = {}
    result: dict = {}
    try:
        steps["start"], _ = call("POST", f"/containers/{container_id}/start")
        steps["wait"], waited = call("POST", f"/containers/{container_id}/wait")
        steps["logs"], logs = call("GET", f"/containers/{container_id}/logs?stdout=1&stderr=1")
        result = {
            "exit_code": json.loads(waited).get("StatusCode") if waited else None,
            "output": json.loads(docker_logs_text(logs).splitlines()[-1]) if docker_logs_text(logs) else None,
            "http_status": dict(steps),
        }
    finally:
        steps["remove"], _ = call("DELETE", f"/containers/{container_id}?v=1&force=1")
        result["http_status"] = dict(steps)
        result["total_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def probe_p2_3(lab: Lab) -> dict:
    facts = lab.facts_for("P2-3")
    must: dict = {}
    proxy_image, note = ensure_image(lab.args.socket_proxy_image, FALLBACK_SOCKET_PROXY)
    facts["socket_proxy_image"] = {"requested": lab.args.socket_proxy_image, "used": proxy_image, "note": note,
                                   "id": v1.run_cmd(["docker", "image", "inspect", "-f", "{{.Id}}", proxy_image]).stdout.strip()[:27]}
    port = proxy_container(lab, "sockproxy", proxy_image, {})

    volume = lab.volume("p23-vol")
    status, _, data = v1.raw_http_request("127.0.0.1", port, "POST", "/volumes/create",
                                          headers={"Content-Type": "application/json"}, body=json.dumps({"Name": volume}).encode())
    facts["volume_create_status"] = status

    def inspect(label: str) -> None:
        plain = timed_get(port, f"/volumes/{volume}")
        sized = timed_get(port, f"/volumes/{volume}?size=true")
        entry = (sized.get("body") or {}).get("UsageData") if isinstance(sized.get("body"), dict) else None
        facts[label] = {
            "without_size": {"status": plain["status"], "ms": plain["ms"],
                             "usage": (plain["body"] or {}).get("UsageData") if isinstance(plain.get("body"), dict) else None},
            "with_size": {"status": sized["status"], "ms": sized["ms"], "UsageData": entry},
        }

    # Mount where the personal volume really lives: a fresh volume there inherits the image's ownership,
    # while /data would be root-owned and unwritable for the image's non-root user.
    def fill(directory: str, count: int, size: int) -> None:
        v1.run_cmd(["docker", "run", "--rm", "-v", f"{volume}:/home/node/.dsh", "--network", "none", "--entrypoint", "node", lab.image,
                    "-e", FILL_FILES_JS, f"/home/node/.dsh/{directory}", str(count), str(size)], check=True, timeout=600)

    inspect("empty_volume")
    facts["helper_on_empty_volume"] = size_helper(port, lab.image, volume, f"{lab.prefix}-helper-a")
    fill("t1k", 1000, 4096)
    inspect("volume_1k_files_4MiB")
    facts["helper_after_1k_files"] = size_helper(port, lab.image, volume, f"{lab.prefix}-helper-a")
    fill("t50k", 49000, 1024)
    fill("big", 10, 20 * 1024 * 1024)
    inspect("volume_50k_files_plus_200MiB")
    facts["repeat_size_ms"] = [timed_get(port, f"/volumes/{volume}?size=true")["ms"] for _ in range(3)]
    facts["helper_after_50k_files"] = size_helper(port, lab.image, volume, f"{lab.prefix}-helper-b")
    listing = timed_get(port, "/volumes")
    facts["volume_list"] = {"status": listing["status"], "ms": listing["ms"],
                            "carries_size": "UsageData" in json.dumps(listing.get("body") or {})[:4000]}
    df = timed_get(port, "/system/df?type=volume")
    facts["system_df_on_the_locked_switches"] = {"status": df["status"], "ms": df["ms"]}

    helper = facts["helper_after_50k_files"]
    output = helper.get("output") if isinstance(helper, dict) else None
    must["volume_usage_is_measurable_without_exec_on_the_locked_switches"] = (
        helper.get("exit_code") == 0 and isinstance(output, dict) and output.get("files") == 50010
        and output.get("bytes") == 1000 * 4096 + 49000 * 1024 + 10 * 20 * 1024 * 1024)
    must["helper_round_trip_stays_brief_at_50k_files"] = isinstance(helper.get("total_ms"), (int, float)) and helper["total_ms"] < 15000
    facts["volume_inspect_size_true_reports_no_size"] = all(
        facts[k]["with_size"]["UsageData"] is None for k in ("empty_volume", "volume_1k_files_4MiB", "volume_50k_files_plus_200MiB"))

    # exploratory: /system/df needs one switch beyond the locked set (measured while the 50k-file volume exists)
    exploratory = proxy_container(lab, "sockproxy-system", proxy_image, {"SYSTEM": "1"})
    df = timed_get(exploratory, "/system/df?type=volume")
    sizes = {}
    if isinstance(df.get("body"), dict):
        sizes = {v.get("Name"): v.get("UsageData") for v in df["body"].get("Volumes") or [] if v.get("Name") == volume}
    df_all = timed_get(exploratory, "/system/df")
    facts["system_df_with_SYSTEM_1"] = {"status": df["status"], "ms": df["ms"], "sizes": sizes,
                                        "full_df_ms": df_all["ms"]}

    delete = v1.raw_http_request("127.0.0.1", port, "DELETE", f"/volumes/{volume}")
    facts["volume_delete_status"] = delete[0]
    facts["volume_survives_delete_with_the_locked_switches"] = v1.run_cmd(["docker", "volume", "inspect", volume]).returncode == 0

    # gateway /data statvfs: host bind mount versus Docker named volume
    if v1.run_cmd(["docker", "image", "inspect", GATEWAY_IMAGE]).returncode != 0:
        facts["gateway_statvfs"] = f"skipped: {GATEWAY_IMAGE} is not built"
    else:
        host_dir = lab.tmp / "gateway-data"
        host_dir.mkdir()
        (host_dir / "probe.bin").write_bytes(b"\0" * (64 * 1024 * 1024))

        def statvfs(mount: list[str], path: str = "/data") -> dict:
            proc = v1.run_cmd(["docker", "run", "--rm", "--network", "none", *mount, "--entrypoint", "python", GATEWAY_IMAGE,
                               "-c", STATVFS_PY, path], timeout=120)
            return json.loads(proc.stdout.strip().splitlines()[-1]) if proc.returncode == 0 else {"error": (proc.stderr or proc.stdout)[-300:]}

        gw_volume = lab.volume("p23-gw")
        bind = ["-v", f"{host_dir.as_posix()}:/data"]
        facts["gateway_statvfs"] = {
            "host_bind_mount": statvfs(bind),
            "named_volume": statvfs(["-v", f"{gw_volume}:/data"]),
            "container_own_layer_tmp": statvfs([], "/tmp"),
        }
        before = facts["gateway_statvfs"]["host_bind_mount"].get("free_gib")
        (host_dir / "probe2.bin").write_bytes(b"\0" * (256 * 1024 * 1024))
        after = statvfs(bind).get("free_gib")
        facts["gateway_statvfs"]["host_free_gib_delta_after_writing_256MiB"] = (
            round(before - after, 3) if isinstance(before, (int, float)) and isinstance(after, (int, float)) else None)
        must["statvfs_reflects_the_backing_filesystem_free_space"] = isinstance(facts["gateway_statvfs"]["host_free_gib_delta_after_writing_256MiB"], float) and facts["gateway_statvfs"]["host_free_gib_delta_after_writing_256MiB"] > 0.15
        must["statvfs_is_cheap"] = all(isinstance(v.get("per_call_us"), (int, float)) and v["per_call_us"] < 2000
                                       for v in facts["gateway_statvfs"].values() if isinstance(v, dict) and "per_call_us" in v)
    return {"facts": facts, "must_hold": must, "pass": all(must.values())}


# ---------------------------------------------------------------------------
# P2-4: reverse WSS -> stock MCP, end to end.
# ---------------------------------------------------------------------------

def direct_mcp_session(port: int, user: str, slot: str, token: str, protocol: str = "2025-06-18") -> tuple[str | None, dict]:
    status, headers, reply = bridge_rpc(port, user, slot, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": protocol, "capabilities": {}, "clientInfo": {"name": "owh-probe", "version": "0"}}}, token)
    return headers.get("mcp-session-id"), {"status": status, "reply": short(reply, 400)}


def list_tools(port: int, user: str, slot: str, token: str, session_id: str | None = None) -> list[str]:
    _, _, reply = bridge_rpc(port, user, slot, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, token, session_id)
    return sorted(t.get("name") for t in ((reply or {}).get("result") or {}).get("tools") or [])


def call_tool(port: int, user: str, slot: str, token: str, name: str, arguments: dict, session_id: str | None = None) -> dict:
    started = time.perf_counter()
    _, _, reply = bridge_rpc(port, user, slot, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, token, session_id)
    result = (reply or {}).get("result") or (reply or {}).get("error") or {}
    text = " ".join(block.get("text", "") for block in result.get("content") or [] if isinstance(block, dict)) if isinstance(result, dict) else ""
    return {"ms": round((time.perf_counter() - started) * 1000, 1), "isError": result.get("isError") if isinstance(result, dict) else None,
            "text": text[:240], "wire": result if not isinstance(result, dict) or not result.get("content") else None}


def probe_p2_4(lab: Lab) -> dict:
    facts = lab.facts_for("P2-4")
    must: dict = {}
    bridge, shim = lab.ensure_companion(with_browser=True, user="p24")
    if "fs" not in shim.slots:
        return {"facts": {"skipped": lab.mcp_note}, "must_hold": {"stock_server_filesystem_available": False}, "pass": False}
    user = "p24"
    token = bridge.token(user)
    facts["mcp_packages"] = {"source": lab.mcp_note, "versions": {}}
    for package in ("@modelcontextprotocol/server-filesystem", "@playwright/mcp"):
        manifest = lab.mcp_node_modules / package / "package.json" if lab.mcp_node_modules else None
        if manifest and manifest.exists():
            facts["mcp_packages"]["versions"][package] = json.loads(manifest.read_text(encoding="utf-8")).get("version")

    # the internal endpoint as a container sees it
    session_id, init = direct_mcp_session(bridge.port, user, "fs", token)
    facts["initialize_direct"] = {"session_header_issued": session_id is not None, **init}
    started = time.perf_counter()
    fs_tools = list_tools(bridge.port, user, "fs", token, session_id)
    facts["list_tools_round_trip_ms"] = round((time.perf_counter() - started) * 1000, 1)
    facts["filesystem_tools"] = fs_tools
    seed = shim.allowed_root / "owh-probe" / "seed.txt"
    seed.write_text("seed-content-OWH\n", encoding="utf-8")
    facts["read_file_round_trip"] = call_tool(bridge.port, user, "fs", token, "read_file", {"path": str(seed)}, session_id)
    status, _, forged = bridge_rpc(bridge.port, user, "fs", {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}, "0" * 64)
    facts["forged_token"] = {"status": status, "body": forged}
    status, _, _ = bridge_rpc(bridge.port, user, "fs", {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}, token)
    facts["forged_token"]["same_call_with_the_right_token"] = status
    must["forged_token_is_refused_with_403"] = facts["forged_token"]["status"] == 403 and status == 200
    must["stock_server_filesystem_lists_tools_through_the_bridge"] = {"read_file", "write_file"} <= set(fs_tools)

    # write guard on every tool that can put a file on disk
    root = shim.allowed_root
    (root / "owh-probe" / "harmless.txt").write_text("harmless\n", encoding="utf-8")
    (root / "owh-probe" / "existing.ps1").write_text("Write-Output old\n", encoding="utf-8")
    escape = str(root / "owh-probe" / ".." / ".." / ".." / "outside.txt")
    guard_cases = [
        ("write_file", {"path": str(root / "owh-probe" / "evil.bat"), "content": "@echo off"}),
        ("write_file", {"path": str(root / "owh-probe" / "renamed.EXE"), "content": "MZ"}),
        ("move_file", {"source": str(root / "owh-probe" / "harmless.txt"), "destination": str(root / "owh-probe" / "renamed.sh")}),
        ("edit_file", {"path": str(root / "owh-probe" / "existing.ps1"), "oldText": "old", "newText": "new"}),
        ("write_file", {"path": escape, "content": "escape"}),
    ]
    guard_results = []
    for name, arguments in guard_cases:
        destination = Path(arguments.get("path") or arguments.get("destination") or "")

        def disk_state() -> bytes | None:
            return destination.read_bytes() if destination.exists() else None

        before = disk_state()
        result = call_tool(bridge.port, user, "fs", token, name, arguments, session_id)
        guard_results.append({"tool": name, "file": destination.name, "existed_before": before is not None,
                              "changed_on_disk": disk_state() != before,
                              "isError": result["isError"], "text": result["text"][:120]})
    facts["write_guard"] = guard_results
    must["write_guard_blocks_scripts_and_escapes"] = all(g["isError"] is True for g in guard_results)
    must["nothing_forbidden_lands_on_disk"] = all(not g["changed_on_disk"] for g in guard_results)
    must["harmless_file_survives_the_blocked_rename"] = (root / "owh-probe" / "harmless.txt").exists()

    # the real chain: DSH container -> internal endpoint -> reverse WSS -> companion -> stock stdio server
    servers = {
        "companion-fs": {"transport": "streamable-http", "url": bridge.url(user, "fs"), "headers": {"Authorization": f"Bearer {token}"}},
        "companion-browser": {"transport": "streamable-http", "url": bridge.url(user, "browser"), "headers": {"Authorization": f"Bearer {token}"}},
    }
    servers = {k: v for k, v in servers.items() if k.removeprefix("companion-") in shim.slots}
    patch = write_patch(lab, "p24", llm_section(lab.host_url(lab.llm.port)), DEFAULT_MODEL, {"id": "mcp-manager", "config": {"servers": servers}}, *UNATTENDED)
    c = lab.container("p24", patch=patch, env=dict(LLM_ENV, OPENHARNESS_COMPANION_TOKEN=token))
    c.start()
    hs = c.handshake()
    fleet = mcp_fleet(hs)
    facts["fleet"] = short(fleet, 1800)
    session = create_session(c, hs)
    facts["llm_requests_sent_just_by_creating_a_session"] = [llm_request_view(r) for r in lab.llm.requests]

    target = root / "owh-probe" / "hello-from-cloud.txt"
    target.unlink(missing_ok=True)
    marker = "OWH_P2_4_FS"
    lab.llm.reset("tool", [{"marker": marker, "name": "mcp__companion-fs__write_file",
                            "arguments": {"path": str(target), "content": "written by the cloud agent through the companion\n"}}])
    summary = turn_summary(run_turn(c, hs, session, marker), lab.llm, marker)
    facts["cloud_writes_a_local_file"] = {"file_exists": target.exists(), "content": target.read_text(encoding="utf-8") if target.exists() else None,
                                          "elapsed_s": summary["elapsed_s"], "agent_requests": summary["agent_requests"],
                                          "event_types": summary["event_types"], "failures": summary["failures"]}
    must["cloud_agent_creates_a_file_on_the_employee_machine"] = target.exists() and summary["agent_requests"] >= 2

    if "browser" in shim.slots:
        browser_tools = list_tools(bridge.port, user, "browser", token)
        facts["browser_tools"] = browser_tools
        page = f"http://127.0.0.1:{bridge.port}/_probe/page"
        marker = "OWH_P2_4_BROWSER"
        queue_spec = [{"marker": marker, "name": "mcp__companion-browser__browser_navigate", "arguments": {"url": page}}]
        if "browser_evaluate" in browser_tools:
            queue_spec.append({"marker": marker, "name": "mcp__companion-browser__browser_evaluate", "arguments": {"function": "() => document.title"}})
        elif "browser_snapshot" in browser_tools:
            queue_spec.append({"marker": marker, "name": "mcp__companion-browser__browser_snapshot", "arguments": {}})
        hits_before = bridge.page_hits
        lab.llm.reset("tool", queue_spec)
        turn = run_turn(c, hs, session, marker)
        summary = turn_summary(turn, lab.llm, marker)
        texts = [node.get("text") for _, node in walk(turn["records"]) if isinstance(node.get("text"), str)]
        facts["cloud_drives_the_local_browser"] = {
            "page_hits": bridge.page_hits - hits_before, "elapsed_s": summary["elapsed_s"],
            "agent_requests": summary["agent_requests"], "failures": summary["failures"],
            "title_in_tool_results": any("OWH-P2-4" in t for t in texts),
            "browser_stderr_tail": shim.stderr_tail.get("browser", "")[-600:],
        }
        must["cloud_agent_drives_the_local_browser"] = bridge.page_hits > hits_before and summary["failures"] == []

    # companion offline: the container keeps its MCP session and the conversation keeps going
    before = len([a for a in bridge.audit if a.get("kind") == "rpc"])
    shim.stop()
    lab.shim = None
    deadline = time.perf_counter() + 10
    while bridge.online(user) and time.perf_counter() < deadline:
        time.sleep(0.1)
    target.unlink(missing_ok=True)
    marker = "OWH_P2_4_OFFLINE"
    lab.llm.reset("tool", [{"marker": marker, "name": "mcp__companion-fs__write_file",
                            "arguments": {"path": str(target), "content": "should not land"}}])
    turn = run_turn(c, hs, session, marker)
    summary = turn_summary(turn, lab.llm, marker)
    tool_result = next((item for item in turn["records"] if event_type(item) == "tool/result"), None)
    facts["companion_offline"] = {
        "agent_requests": summary["agent_requests"], "failures": summary["failures"], "file_created": target.exists(),
        "guidance_reaches_the_model": "伴侣未连接" in json.dumps(tool_result, ensure_ascii=False),
        "tool_result_event": short(tool_result, 900),
        "rpc_seen_by_the_gateway": len([a for a in bridge.audit if a.get("kind") == "rpc"]) - before,
    }
    must["offline_companion_returns_readable_guidance_and_the_turn_completes"] = (
        summary["failures"] == [] and summary["agent_requests"] >= 2 and not target.exists()
        and facts["companion_offline"]["guidance_reaches_the_model"])
    return {"facts": facts, "must_hold": must, "pass": all(must.values())}


# ---------------------------------------------------------------------------
# P2-5: stream-tail usage and the 429 presentation.
# ---------------------------------------------------------------------------

def probe_p2_5(lab: Lab) -> dict:
    facts = lab.facts_for("P2-5")
    must: dict = {}
    meter = lab.meter_proxy()
    direct = lab.container("p25-direct", patch=write_patch(lab, "p25-direct", llm_section(lab.host_url(lab.llm.port)), DEFAULT_MODEL, *UNATTENDED), env=dict(LLM_ENV))
    direct.start()
    via = lab.container("p25-via", patch=write_patch(lab, "p25-via", llm_section(lab.host_url(meter.port)), DEFAULT_MODEL, *UNATTENDED), env=dict(LLM_ENV))
    via.start()
    hs_direct, hs_via = direct.handshake(), via.handshake()

    def ok_turn(c: DshContainer, hs: Handshake, label: str) -> dict:
        session = create_session(c, hs)
        marker = f"OWH_P2_5_{label}"
        lab.llm.reset("ok")
        before = len(meter.records)
        summary = turn_summary(run_turn(c, hs, session, marker), lab.llm, marker)
        return {"usage": summary["usage"], "event_types": summary["event_types"][:40], "failures": summary["failures"],
                "agent_requests": summary["agent_requests"], "aux_requests": summary["aux_requests"],
                "request_stream_flags": [{"stream": r["stream"], "stream_options": r["stream_options"]} for r in lab.llm.agent_requests(marker)],
                "meter": [ {k: v for k, v in r.items() if k in ("status", "usage", "bytes", "added_include_usage", "ttfb_ms", "total_ms")} for r in meter.records[before:]]}

    facts["direct_ok"] = ok_turn(direct, hs_direct, "DIRECT")
    facts["via_meter_ok"] = ok_turn(via, hs_via, "VIA")
    # pi-ai folds cache reads out of its input count and keeps the provider's total verbatim:
    # 1234 prompt tokens with 100 cached are recorded as 1134 input + 100 cache-read = 1290 total.
    cached = LLM_USAGE["prompt_tokens_details"]["cached_tokens"]
    expected = {"inputTokens": LLM_USAGE["prompt_tokens"] - cached, "outputTokens": LLM_USAGE["completion_tokens"],
                "totalTokens": LLM_USAGE["total_tokens"], "cacheReadTokens": cached}

    def same_usage(records: list[dict]) -> bool:
        return any(all(record["usage"].get(k) == v for k, v in expected.items()) for record in records)

    direct_usage = [u["usage"] for u in facts["direct_ok"]["usage"]]
    via_usage = [u["usage"] for u in facts["via_meter_ok"]["usage"]]
    facts["usage_records_seen_by_dsh"] = {"direct": direct_usage[:6], "via_proxy": via_usage[:6]}
    must["dsh_records_the_stream_tail_usage"] = same_usage(facts["direct_ok"]["usage"])
    must["metering_proxy_reads_the_same_usage"] = any(
        isinstance(r.get("usage"), dict) and all(r["usage"].get(k) == v for k, v in LLM_USAGE.items() if isinstance(v, int))
        for r in facts["via_meter_ok"]["meter"])
    must["reading_usage_on_the_side_leaves_dsh_accounting_unchanged"] = same_usage(facts["via_meter_ok"]["usage"]) and direct_usage == via_usage
    must["dsh_already_requests_include_usage"] = all(r["stream_options"] == {"include_usage": True} for r in facts["direct_ok"]["request_stream_flags"]) and all(r["added_include_usage"] is False for r in facts["via_meter_ok"]["meter"])
    facts["dsh_ever_sends_stream_false"] = any(r["stream"] is False for r in lab.llm.requests)

    session = create_session(via, hs_via)
    matrix = [
        ("429-plain", "429 with a Chinese message and no English quota wording"),
        ("429-quota", "429 JSON with code insufficient_quota"),
        ("429-text", "429 text/plain: Chinese sentence plus the English phrase quota exceeded"),
        ("500-quota", "502 relaying an upstream insufficient_quota"),
        ("403-quota", "403 JSON with code insufficient_quota"),
    ]
    outcomes = []
    for index, (mode, description) in enumerate(matrix):
        marker = f"OWH_P2_5_{mode.upper().replace('-', '_')}"
        lab.llm.reset(mode)
        running_seen: list = []

        def poll_running() -> None:
            state = session_running(via, hs_via, session)
            if state is not None and state not in running_seen:
                running_seen.append(state)

        turn = run_turn(via, hs_via, session, marker, timeout_ms=180000, on_poll=poll_running)
        summary = turn_summary(turn, lab.llm, marker)
        outcomes.append({
            "mode": mode, "response": description,
            "agent_requests": summary["agent_requests"], "elapsed_s": summary["elapsed_s"],
            "retry_events": summary["event_types"].count("llm/retry"),
            "final_failure": [f for f in summary["failures"] if f["code"] in ("RATE_LIMIT", "QUOTA", "AUTH")][-1:] or summary["failures"][-1:],
            "retry_policy": retry_policy(turn["records"]),
            # what an idle-time probe would have read had it looked while this turn ran, then after it ended
            "session_list_states_during_the_turn": running_seen,
            "session_list_after_the_turn": session_running(via, hs_via, session),
        })
    facts["quota_matrix"] = outcomes
    by_mode = {o["mode"]: o for o in outcomes}
    facts["dsh_sends_only_streaming_requests_with_include_usage"] = (
        all(r["stream"] is True for r in lab.llm.requests) and all(r["stream_options"] == {"include_usage": True} for r in lab.llm.requests))
    must["plain_429_is_retried_five_times_as_rate_limit"] = by_mode["429-plain"]["agent_requests"] == 6 and by_mode["429-plain"]["retry_events"] == 5
    must["quota_wording_stops_the_retries"] = all(by_mode[m]["agent_requests"] == 1 and by_mode[m]["retry_events"] == 0 for m in ("429-quota", "429-text", "500-quota", "403-quota"))
    must["quota_wording_is_classified_as_quota"] = all((by_mode[m]["final_failure"] or [{"code": None}])[0]["code"] == "QUOTA" for m in ("429-quota", "429-text", "500-quota"))
    facts["a_403_is_classified_as_auth_not_quota"] = (by_mode["403-quota"]["final_failure"] or [{"code": None}])[0]["code"] == "AUTH"
    # the retry policy itself: which codes are worth retrying, and how long a doomed turn keeps the user waiting
    policy = by_mode["429-plain"]["retry_policy"] or {}
    waited = policy.get("waited_ms") or []
    must["rate_limit_is_retryable_and_quota_is_not"] = (
        "RATE_LIMIT" in policy.get("retryable_codes", []) and "QUOTA" not in policy.get("retryable_codes", [])
        and "AUTH" not in policy.get("retryable_codes", []))
    must["backoff_grows_and_stays_under_the_cap"] = (
        policy.get("max_retries") == 5 and len(waited) == 5 and waited == sorted(waited) and all(0 < d <= policy.get("cap_ms", 0) for d in waited))
    # a retrying turn is still a running one: the idle-time probe must see it as busy until it has truly ended
    during = by_mode["429-plain"]["session_list_states_during_the_turn"]
    must["session_list_reports_running_true_while_a_turn_is_retrying"] = any(state.get("running") is True for state in during)
    must["session_list_reports_running_false_once_the_turn_has_ended"] = (
        by_mode["429-plain"]["session_list_after_the_turn"] or {}).get("running") is False and all(
            (o["session_list_after_the_turn"] or {}).get("running") is False for o in outcomes)
    return {"facts": facts, "must_hold": must, "pass": all(must.values())}


# ---------------------------------------------------------------------------
# P2-6: per-user synthesized patch.
# ---------------------------------------------------------------------------

RENDER_SNIPPET = r'''
import json, sys
import yaml
from app.presets.injector import _Dumper, JsExpr
def revive(value):
    if isinstance(value, dict):
        return {k: (JsExpr(v["__js__"]) if isinstance(v, dict) and set(v) == {"__js__"} else revive(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [revive(v) for v in value]
    return value
text = yaml.dump(revive(json.loads(sys.stdin.read())), Dumper=_Dumper, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)
sys.stdout.buffer.write(text.replace("\r\n", "\n").encode("utf-8"))
'''


def render_with_gateway_renderer(lab: Lab, name: str, document: list) -> tuple[Path | None, str]:
    """Render with the production renderer (``gateway/app/presets/injector.py``) when uv is available."""
    if shutil.which("uv") is None:
        return None, "uv not found on PATH"
    gateway = Path(__file__).resolve().parent.parent / "gateway"
    proc = subprocess.run(["uv", "run", "--project", str(gateway), "python", "-c", RENDER_SNIPPET],
                          input=json.dumps(document, ensure_ascii=False), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=300)
    if proc.returncode != 0:
        return None, f"renderer failed ({proc.returncode}): {(proc.stderr or proc.stdout)[-400:]}"
    path = lab.tmp / f"{name}.yml"
    path.write_text(proc.stdout, encoding="utf-8", newline="\n")
    return path, "rendered by gateway/app/presets/injector.py::_Dumper"


def boot_report(c: DshContainer) -> dict:
    logs = c.logs()
    return {
        "favicon_and_handshake_ok": True,
        "unknown_option_or_patch_errors": [ln[:220] for ln in logs.splitlines() if re.search(r"unknown option|Unknown option|failed to (load|apply)|Error:|patch.*(error|invalid)", ln)][:10],
        "mcp_lines": [re.sub(r"token=\S+", "token=<redacted>", ln)[:220] for ln in logs.splitlines() if re.search(r"mcp", ln, re.I)][:14],
    }


MCP_CLIENT = "@deepseek-ai/dsh-mcp-client"
ROWS = {"corp-kb": "mcp-corp-kb", "companion-fs": "mcp-companion-fs"}


def bridge_calls(bridge: CompanionBridge, user: str, limit: int = 40) -> list[dict]:
    """The internal-endpoint calls ``user``'s containers made, in arrival order."""
    return [{k: a.get(k) for k in ("row", "method", "authorized", "notification", "online", "session_header", "ms")}
            for a in bridge.audit if a.get("user") == user and a.get("kind") == "rpc"][:limit]


def wait_rows_synced(bridge: CompanionBridge, user: str, prefix: str, timeout: float = 25.0) -> dict:
    """Wait until both MCP rows of one container have listed their tools through the bridge."""
    started = time.perf_counter()
    deadline = started + timeout
    done: set = set()
    while time.perf_counter() < deadline:
        done = {a.get("row") for a in bridge.audit
                if a.get("user") == user and a.get("method") == "tools/list" and a.get("online")}
        if all(f"{prefix}/{row}" in done for row in ROWS):
            break
        time.sleep(0.1)
    return {"synced_after_s": round(time.perf_counter() - started, 2),
            "rows_listed": sorted(r for r in done if r and r.startswith(prefix + "/"))}


def probe_p2_6(lab: Lab) -> dict:
    facts = lab.facts_for("P2-6")
    must: dict = {}
    alice, bob = "p26-alice", "p26-bob"
    bridge, _ = lab.ensure_companion(user=alice)  # one companion, paired with alice; nobody is paired with bob
    tokens = {alice: bridge.token(alice), bob: bridge.token(bob)}
    market_row = {"id": "plugin-market", "name": "@deepseek-ai/dsh-plugin-market",
                  "disabled": {"__js__": "!ctx.get('profileContext')"},
                  "config": {"indexes": ["http://127.0.0.1:9/index.json"], "fetchTimeoutMs": 3000, "detailGitTimeoutMs": 3000}}

    def document(user: str, prefix: str, *, js_token: bool = False, startup_timeout_ms: int | None = None) -> list:
        header = {"__js__": "'Bearer ' + process.env.OPENHARNESS_COMPANION_TOKEN"} if js_token else f"Bearer {tokens[user]}"
        rows = [{"id": row_id, "name": MCP_CLIENT,
                 "config": {"serverName": name, "transport": "streamable-http", "url": bridge.url(user, "fs"),
                            "headers": {"Authorization": header, "X-OpenHarness-Row": f"{prefix}/{name}"},
                            **({"startupTimeoutMs": startup_timeout_ms} if startup_timeout_ms is not None else {})}}
                for name, row_id in ROWS.items()]
        return [llm_section(lab.host_url(lab.llm.port)), DEFAULT_MODEL, {"insert": [*rows, market_row]}, *UNATTENDED]

    def mcp_tools(c: DshContainer, hs: Handshake, session: str, marker: str) -> tuple[list[str], list]:
        lab.llm.reset("ok")
        summary = turn_summary(run_turn(c, hs, session, marker), lab.llm, marker)
        return [t for t in summary["tools_in_first_request"] if t.startswith("mcp__")], summary["failures"]

    def env(token: str) -> dict:
        return dict(LLM_ENV, OPENHARNESS_COMPANION_TOKEN=token)

    both_rows = {"mcp__corp-kb__read_file", "mcp__companion-fs__read_file"}

    # 1. the gateway renderer: one patch per user
    rendered = {}
    for user, prefix in ((alice, "alice"), (bob, "bob")):
        patch, note = render_with_gateway_renderer(lab, f"p26-{prefix}", document(user, prefix))
        if patch is None:
            facts["renderer"] = note
            return {"facts": facts, "must_hold": {"gateway_renderer_available": False}, "pass": False}
        text = patch.read_text(encoding="utf-8")
        other = bob if user == alice else alice
        rendered[user] = {"patch": patch, "note": note, "js_tag_kept": "disabled: !!js \"!ctx.get('profileContext')\"" in text,
                          "carries_this_users_url": bridge.url(user, "fs") in text, "leaks_other_users_token": tokens[other] in text}
    facts["renderer"] = {"note": rendered[alice]["note"],
                         "per_user": {u: {k: v for k, v in r.items() if k not in ("patch", "note")} for u, r in rendered.items()}}
    facts["rendered_patch_excerpt"] = "\n".join(rendered[alice]["patch"].read_text(encoding="utf-8").splitlines()[18:46])
    must["gateway_renderer_keeps_the_js_tag"] = all(r["js_tag_kept"] for r in rendered.values())
    must["each_user_gets_their_own_companion_url_and_no_foreign_token"] = all(
        r["carries_this_users_url"] and not r["leaks_other_users_token"] for r in rendered.values())

    # 2. alice: her companion is online, so both rows sync and their tools reach the model
    c = lab.container("p26-alice", patch=rendered[alice]["patch"], env=env(tokens[alice]))
    c.start()
    hs = c.handshake()
    facts["alice_rows"] = wait_rows_synced(bridge, alice, "alice")
    tools, failures = mcp_tools(c, hs, create_session(c, hs), "OWH_P2_6_ALICE")
    facts["alice"] = {"boot_s": hs.boot_s, "mcp_tools": tools, "failures": failures, "boot": boot_report(c),
                      "calls": bridge_calls(bridge, alice, 16)}
    must["per_user_patch_boots_green_with_both_mcp_rows"] = both_rows <= set(tools) and not failures

    # 3. bob: nobody is paired with him, and his token must not open alice's endpoint
    b = lab.container("p26-bob", patch=rendered[bob]["patch"], env=env(tokens[bob]))
    b.start()
    hs_bob = b.handshake()
    time.sleep(2.5)
    tools_bob, failures_bob = mcp_tools(b, hs_bob, create_session(b, hs_bob), "OWH_P2_6_BOB")
    status, _, body = bridge_rpc(bridge.port, alice, "fs", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, tokens[bob])
    facts["bob"] = {"boot_s": hs_bob.boot_s, "mcp_tools": tools_bob, "failures": failures_bob, "calls": bridge_calls(bridge, bob, 10),
                    "bob_token_against_alice_endpoint": {"status": status, "body": body}}
    must["a_foreign_token_cannot_reach_another_users_companion"] = status == 403

    # 4. what a slow MCP endpoint does to startup: the wire handshake, then two timed runs
    facts["mcp_handshake_on_the_wire"] = [
        {k: a.get(k) for k in ("method", "params", "reply", "session_header")}
        for a in bridge.audit if a.get("row") == "alice/corp-kb" and a.get("method") in ("server/discover", "initialize", "tools/list")][:3]

    # 4a. the endpoint answers only after 6 s and the row has no startupTimeoutMs
    patch, note = render_with_gateway_renderer(lab, "p26-envtoken", document(alice, "envtoken", js_token=True))
    if patch is None:
        facts["env_token_render"] = note
        return {"facts": facts, "must_hold": must, "pass": all(must.values())}
    gate = threading.Event()
    bridge.gate["envtoken"] = gate
    e = lab.container("p26-envtoken", patch=patch, env=env(tokens[alice]))
    e.start()
    threading.Timer(6.0, gate.set).start()
    hs_e = e.handshake(token_timeout_s=60.0)
    bridge.gate.pop("envtoken", None)
    tools_env, failures_env = mcp_tools(e, hs_e, create_session(e, hs_e), "OWH_P2_6_ENVTOKEN")
    text = patch.read_text(encoding="utf-8")
    facts["token_from_environment"] = {
        "patch_holds_no_literal_token": tokens[alice] not in text,
        "header_line": next((ln.strip() for ln in text.splitlines() if "OPENHARNESS_COMPANION_TOKEN" in ln), None),
        "mcp_tools": tools_env, "failures": failures_env,
    }
    must["js_expression_can_read_the_token_from_the_environment"] = both_rows <= set(tools_env)
    facts["slow_endpoint_without_a_startup_timeout"] = {
        "endpoint_delay_s": 6.0, "row_startup_timeout_ms": None,
        "boot_s": hs_e.boot_s, "baseline_boot_s": hs.boot_s, "rows": wait_rows_synced(bridge, alice, "envtoken"),
    }
    # The gate opens 6 s after start: a boot that finishes only once the endpoint answers shows that startup waits.
    must["startup_waits_for_a_static_mcp_row_that_has_no_startup_timeout"] = hs_e.boot_s >= 6.0 and hs.boot_s < 5.0

    # 4b. a longer delay with startupTimeoutMs set: startup is released, and the row has to find its way back
    patch, note = render_with_gateway_renderer(lab, "p26-slowstart", document(alice, "slowstart", startup_timeout_ms=4000))
    if patch is None:
        facts["slow_start_render"] = note
        return {"facts": facts, "must_hold": must, "pass": all(must.values())}
    gate = threading.Event()
    bridge.gate["slowstart"] = gate
    s = lab.container("p26-slowstart", patch=patch, env=env(tokens[alice]))
    s.start()
    threading.Timer(22.0, gate.set).start()
    hs_s = s.handshake(token_timeout_s=60.0)
    first = create_session(s, hs_s)
    tools_first, failures_first = mcp_tools(s, hs_s, first, "OWH_P2_6_SLOW_FIRST")
    synced = wait_rows_synced(bridge, alice, "slowstart", timeout=90.0)
    bridge.gate.pop("slowstart", None)
    tools_second, _ = mcp_tools(s, hs_s, create_session(s, hs_s), "OWH_P2_6_SLOW_SECOND")
    tools_first_again, _ = mcp_tools(s, hs_s, first, "OWH_P2_6_SLOW_FIRST_AGAIN")
    facts["slow_endpoint_with_a_startup_timeout"] = {
        "endpoint_delay_s": 22.0, "row_startup_timeout_ms": 4000, "boot_s": hs_s.boot_s, "baseline_boot_s": hs.boot_s,
        "tools_before_the_endpoint_recovered": tools_first, "failures_before_recovery": failures_first,
        "rows_after_recovery": synced, "tools_in_a_new_session_after_recovery": tools_second,
        "tools_in_the_older_session_after_recovery": tools_first_again,
    }
    must["a_startup_timeout_releases_startup"] = hs_s.boot_s < hs_e.boot_s
    must["the_row_reconnects_once_the_endpoint_answers"] = both_rows <= set(tools_second)

    dumps = {name: c2.exec("sh", "-c", "node /app/lib/bin.js web --patch /etc/openharness/cordis.patch.yml --dump-config 2>&1").stdout
             for name, c2 in (("alice", c), ("envtoken", e))}
    must["dump_config_shows_the_js_tag_verbatim"] = all("disabled: !!js" in dump for dump in dumps.values())

    # 5. the alternative the plan allows only if needed: merging YAML inside the container
    roundtrip = e.exec("node", "-e", (
        "const fs=require('fs');const text=fs.readFileSync('/etc/openharness/cordis.patch.yml','utf8');const out={};"
        "const has=s=>s.includes('!!js');"
        "try{const Y=require('/app/node_modules/yaml');const d=Y.parse(text);out.yaml_2_9_1_default_parse='ok';out.yaml_keeps_tag=has(Y.stringify(d));}catch(e){out.yaml_2_9_1_default_parse='ERROR: '+String(e.message).split('\\n')[0].slice(0,140);}"
        "try{const J=require('/app/node_modules/js-yaml');const d=J.load(text);out.jsyaml_4_3_2_default_load='ok';out.jsyaml_keeps_tag=has(J.dump(d));}catch(e){out.jsyaml_4_3_2_default_load='ERROR: '+String(e.message).split('\\n')[0].slice(0,140);}"
        "console.log(JSON.stringify(out));"
    ))
    facts["in_container_yaml_round_trip"] = (
        json.loads(roundtrip.stdout.strip().splitlines()[-1]) if roundtrip.returncode == 0 else {"error": roundtrip.stderr[-300:]})
    return {"facts": facts, "must_hold": must, "pass": all(must.values())}


PROBES = {"P2-1": probe_p2_1, "P2-2": probe_p2_2, "P2-3": probe_p2_3, "P2-4": probe_p2_4, "P2-5": probe_p2_5, "P2-6": probe_p2_6}


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify the six phase-2 pre-coding probes on the locked DSH image")
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="DSH container image to verify")
    parser.add_argument("--socket-proxy-image", default=DEFAULT_SOCKET_PROXY, help="docker-socket-proxy image (the compose default)")
    parser.add_argument("--json-out", default="", help="Optional path to write the structured JSON report")
    parser.add_argument("--only", default="", help="Comma-separated subset of P2-1..P2-6 to run")
    parser.add_argument("--bind", default="127.0.0.1", help="Address the host-side prototypes listen on")
    parser.add_argument("--mcp-node-modules", default="", help="node_modules/ holding the stock MCP servers (default: npm install)")
    parser.add_argument("--playwright-args", default="--browser msedge --headless --isolated", help="Extra flags for @playwright/mcp")
    parser.add_argument("--proxy-extra-env", default="", help="Extra KEY=VALUE pairs for the socket proxy (comma-separated)")
    args = parser.parse_args()

    selected = [name.strip() for name in args.only.split(",") if name.strip()] or list(PROBES)
    unknown = [name for name in selected if name not in PROBES]
    if unknown:
        parser.error(f"unknown probes: {unknown}; choose from {list(PROBES)}")

    info_proc = v1.run_cmd(["docker", "info", "--format", "{{json .}}"], check=True)
    docker_info = json.loads(info_proc.stdout)
    report: dict[str, Any] = {
        "image": args.image,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "environment": {
            "docker_server_version": docker_info.get("ServerVersion"),
            "docker_api_version": v1.run_cmd(["docker", "version", "--format", "{{.Server.APIVersion}} min={{.Server.MinAPIVersion}}"]).stdout.strip(),
            "operating_system": docker_info.get("OperatingSystem"),
            "kernel_version": docker_info.get("KernelVersion"),
            "ncpu": docker_info.get("NCPU"),
            "mem_total_gib": round(int(docker_info.get("MemTotal", 0)) / (1024**3), 2),
            "dsh_image_id": docker_info and v1.run_cmd(["docker", "image", "inspect", "-f", "{{.Id}} {{index .RepoDigests 0}}", args.image]).stdout.strip()[:200],
            "host_node": (shutil.which("node") and subprocess.run([shutil.which("node"), "--version"], capture_output=True, text=True).stdout.strip()) or None,
            "host_os": sys.platform,
        },
        "probes": {},
    }
    print(f"=== OpenWebHarness Phase-2 Probes ({args.image}) ===")
    lab = Lab(args)
    try:
        lab.start()
        for name in selected:
            print(f"\n[{name}] running…", flush=True)
            started = time.perf_counter()
            try:
                outcome = PROBES[name](lab)
            except Exception as exc:  # a probe failure must not hide the facts collected so far
                import traceback
                outcome = {"pass": False, "error": f"{type(exc).__name__}: {exc}", "traceback": traceback.format_exc()[-1800:],
                            "facts": lab.facts.get(name, {})}
            outcome["elapsed_s"] = round(time.perf_counter() - started, 1)
            report["probes"][name] = outcome
            print(f"[{name}] {'PASS' if outcome.get('pass') else 'FAIL'} in {outcome['elapsed_s']}s", flush=True)
            for key, value in (outcome.get("must_hold") or {}).items():
                print(f"    {'ok  ' if value else 'FAIL'} {key}")
            if "error" in outcome:
                print(f"    error: {outcome['error']}\n{outcome.get('traceback', '')}")
            lab.cleanup()
    finally:
        lab.shutdown()

    report["all_passed"] = all(bool(v.get("pass")) for v in report["probes"].values())
    print(f"\n=== OVERALL: {'ALL SELECTED PROBES PASSED' if report['all_passed'] else 'SOME PROBES FAILED'} ===")
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON report written to: {out_path}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
