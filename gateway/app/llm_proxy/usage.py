"""Read-only SSE / JSON usage extraction and conditional ``include_usage`` helper.

Per ADR-004 and P2-5:
- ``dsh-llm-pi-ai`` already sends ``stream: true`` and
  ``stream_options.include_usage: true``; when present, the request body is
  forwarded byte-for-byte untouched. Only when ``stream: true`` and
  ``include_usage`` is missing does the proxy inject it — or when the client
  set it to ``false``: metering is not the client's choice, so that is
  overridden the same way.
- Response bytes are never rewritten; ``SseUsageTap`` and ``JsonUsageTap``
  observe chunks read-only and keep upstream raw ``prompt_tokens`` alongside
  ``cached_tokens``.
"""

from __future__ import annotations

import codecs
import json
from dataclasses import dataclass
from typing import Any

MAX_TAP_BUFFER_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap per line / JSON body

_USAGE_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "prompt_cache_hit_tokens",
    }
)


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    """Normalized raw upstream token counts."""

    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    total_tokens: int


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(0, value)


def extract_usage(raw: Any) -> UsageSnapshot | None:
    """Extract token counts from an OpenAI/DeepSeek/vLLM ``usage`` mapping."""
    if not isinstance(raw, dict):
        return None
    if not any(_nonneg_int(raw.get(key)) is not None for key in _USAGE_KEYS):
        return None

    prompt_tokens = _nonneg_int(raw.get("prompt_tokens"))
    if prompt_tokens is None:
        prompt_tokens = _nonneg_int(raw.get("input_tokens")) or 0

    completion_tokens = _nonneg_int(raw.get("completion_tokens"))
    if completion_tokens is None:
        completion_tokens = _nonneg_int(raw.get("output_tokens")) or 0

    cached_tokens: int | None = None
    prompt_details = raw.get("prompt_tokens_details")
    if isinstance(prompt_details, dict):
        cached_tokens = _nonneg_int(prompt_details.get("cached_tokens"))
    if cached_tokens is None:
        cached_tokens = _nonneg_int(raw.get("prompt_cache_hit_tokens"))
    if cached_tokens is None:
        cached_tokens = _nonneg_int(raw.get("cached_tokens"))
    if cached_tokens is None:
        input_details = raw.get("input_tokens_details")
        if isinstance(input_details, dict):
            cached_tokens = _nonneg_int(input_details.get("cached_tokens"))
    if cached_tokens is None:
        cached_tokens = 0

    total_tokens = _nonneg_int(raw.get("total_tokens"))
    if total_tokens is None or (total_tokens == 0 and (prompt_tokens > 0 or completion_tokens > 0)):
        total_tokens = prompt_tokens + completion_tokens

    return UsageSnapshot(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
        total_tokens=total_tokens,
    )


def is_completion_path(subpath: str) -> bool:
    """True for the completions endpoints whose answers are expected to carry ``usage``."""
    return subpath.rstrip("/").endswith(("chat/completions", "completions"))


def _reencode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def prepare_llm_request_body(
    method: str,
    subpath: str,
    raw_body: bytes,
) -> tuple[bytes, str | None]:
    """Inspect a completions POST body, ensuring ``include_usage`` on streams.

    A stream that arrives without ``include_usage``, or with it explicitly
    turned off, gets it turned on: otherwise the stream ends without a usage
    figure and the request would leave no trace in the ledger.
    """
    if method.upper() != "POST" or not raw_body:
        return raw_body, None
    if not is_completion_path(subpath):
        return raw_body, None

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw_body, None
    if not isinstance(payload, dict):
        return raw_body, None

    raw_model = payload.get("model")
    requested_model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

    if payload.get("stream") is True:
        stream_options = payload.get("stream_options")
        if stream_options is None:
            payload["stream_options"] = {"include_usage": True}
            return _reencode(payload), requested_model
        if isinstance(stream_options, dict) and stream_options.get("include_usage") is not True:
            stream_options["include_usage"] = True
            return _reencode(payload), requested_model

    return raw_body, requested_model


class SseUsageTap:
    """Read-only incremental SSE observer extracting ``model`` and tail ``usage``."""

    def __init__(self, *, max_line_bytes: int = MAX_TAP_BUFFER_BYTES) -> None:
        self._max_line_bytes = max_line_bytes
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buf = ""
        self._oversized = False
        self.usage: UsageSnapshot | None = None
        self.model: str | None = None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        text = self._decoder.decode(chunk, final=False)
        if not text:
            return
        self._consume_text(text)

    def finish(self) -> None:
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._consume_text(tail)
        if self._buf and not self._oversized:
            self._process_line(self._buf.rstrip("\r"))
        self._buf = ""
        self._oversized = False

    def _consume_text(self, text: str) -> None:
        start = 0
        while True:
            idx = text.find("\n", start)
            if idx == -1:
                fragment = text[start:]
                if not self._oversized:
                    if len(self._buf) + len(fragment) > self._max_line_bytes:
                        self._buf = ""
                        self._oversized = True
                    else:
                        self._buf += fragment
                return
            fragment = text[start:idx]
            if self._oversized:
                self._buf = ""
                self._oversized = False
            else:
                line = self._buf + fragment
                self._buf = ""
                if len(line) <= self._max_line_bytes:
                    self._process_line(line.rstrip("\r"))
            start = idx + 1

    def _process_line(self, line: str) -> None:
        if not line.startswith("data:"):
            return
        payload = line[5:].lstrip()
        if not payload or payload == "[DONE]":
            return
        if '"usage"' not in payload and (self.model is not None or '"model"' not in payload):
            return
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(obj, dict):
            return
        if self.model is None:
            raw_model = obj.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                self.model = raw_model.strip()
        if "usage" in obj and obj["usage"] is not None:
            parsed = extract_usage(obj["usage"])
            if parsed is not None:
                self.usage = parsed


class JsonUsageTap:
    """Read-only observer for non-streaming OpenAI JSON responses."""

    def __init__(self, *, max_body_bytes: int = MAX_TAP_BUFFER_BYTES) -> None:
        self._max_body_bytes = max_body_bytes
        self._buf = bytearray()
        self._overflow = False
        self.usage: UsageSnapshot | None = None
        self.model: str | None = None

    def feed(self, chunk: bytes) -> None:
        if not chunk or self._overflow:
            return
        if len(self._buf) + len(chunk) > self._max_body_bytes:
            self._overflow = True
            self._buf.clear()
            return
        self._buf.extend(chunk)

    def finish(self) -> None:
        if self._overflow or not self._buf:
            return
        try:
            obj = json.loads(self._buf.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        finally:
            self._buf.clear()
        if not isinstance(obj, dict):
            return
        raw_model = obj.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            self.model = raw_model.strip()
        if "usage" in obj and obj["usage"] is not None:
            self.usage = extract_usage(obj["usage"])
