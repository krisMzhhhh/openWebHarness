"""Built-in OpenAI-compatible streaming LLM metering proxy and quota guard."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from anyio import CancelScope
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from app.auth.llm_tokens import LlmTokenClaims, parse_and_verify_llm_token
from app.companion.tokens import normalize_ip
from app.config import Settings
from app.llm_proxy.store import (
    UNMETERED_CLIENT_STATUS,
    UNMETERED_UPSTREAM_STATUS,
    LlmUsageStore,
    QuotaCheckResult,
    UsageRecord,
)
from app.llm_proxy.usage import (
    JsonUsageTap,
    SseUsageTap,
    is_completion_path,
    prepare_llm_request_body,
)
from app.presets.manager import PresetLoadError, PresetManager
from app.presets.schemas import is_allowed_llm_api_key_env, validate_llm_base_url
from app.runtime.base import RuntimeBackend, StateStore

logger = logging.getLogger(__name__)

_NO_STORE = {"cache-control": "no-store"}
MAX_PROBE_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB cap for /models probe payloads
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
_STRIP_REQUEST_HEADERS = frozenset(
    {
        "host",
        "authorization",
        "content-length",
        "accept-encoding",
        "forwarded",
        "x-real-ip",
    }
)


def _parse_probe_models(payload: Any) -> list[dict[str, Any]] | None:
    """Extract normalized OpenAI-style model rows from a ``/models`` JSON payload."""
    raw_items: Any = None
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_items = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_items = payload["models"]
    elif isinstance(payload, list):
        raw_items = payload
    if not isinstance(raw_items, list):
        return None

    def _positive_int(item: dict[str, Any], *keys: str) -> int | None:
        for key in keys:
            val = item.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return val
        return None

    parsed: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        if isinstance(item, str):
            model_id = item.strip()
            if not model_id or model_id in parsed:
                continue
            parsed[model_id] = {
                "id": model_id,
                "name": model_id,
                "context_window": None,
                "max_tokens": None,
            }
            continue
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id") or item.get("model")
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        model_id = raw_id.strip()
        if model_id in parsed:
            continue
        raw_name = item.get("name") or item.get("display_name")
        display_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else model_id
        parsed[model_id] = {
            "id": model_id,
            "name": display_name,
            "context_window": _positive_int(
                item,
                "context_window",
                "context_length",
                "max_context_length",
                "input_token_limit",
                "max_model_len",
            ),
            "max_tokens": _positive_int(
                item,
                "max_output_tokens",
                "max_tokens",
                "output_token_limit",
                "max_completion_tokens",
            ),
        }
    return sorted(parsed.values(), key=lambda entry: entry["id"])


class UpstreamConfigError(RuntimeError):
    """Raised when a role preset's upstream LLM endpoint or gateway secret key is invalid."""


@dataclass(frozen=True, slots=True)
class LlmUpstreamConfig:
    """Resolved upstream LLM target and gateway env var name holding the real API key."""

    base_url: str
    api_key_env: str


@dataclass(slots=True)
class _StreamLedger:
    """Per-request ledger state shared by the stream body and the response around it."""

    settled: bool = False
    upstream_failed: bool = False


def _openai_error(
    status_code: int,
    message: str,
    *,
    err_type: str,
    code: str,
) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "message": message,
                "type": err_type,
                "param": None,
                "code": code,
            }
        },
        status_code=status_code,
        headers=_NO_STORE,
    )


def _extract_bearer(raw_header: str | None) -> str | None:
    if not raw_header:
        return None
    parts = raw_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _connection_tokens(headers: list[tuple[str, str]]) -> set[str]:
    tokens: set[str] = set()
    for name, value in headers:
        if name.lower() == "connection":
            for item in value.split(","):
                cleaned = item.strip().lower()
                if cleaned:
                    tokens.add(cleaned)
    return tokens


class _LlmStreamingResponse(StreamingResponse):
    """StreamingResponse guaranteeing synchronous stream-counter release and upstream close."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        status_code: int,
        raw_headers: list[tuple[bytes, bytes]],
        on_settle: Callable[[], None],
        on_release: Callable[[], None],
        on_close: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(content=content, status_code=status_code, media_type=None)
        self.raw_headers = raw_headers
        self._on_settle = on_settle
        self._on_release = on_release
        self._on_close = on_close
        self._released = False
        self._closed = False

    def _release_once(self) -> None:
        if not self._released:
            self._released = True
            self._on_release()

    async def _close_once(self) -> None:
        if not self._closed:
            self._closed = True
            await self._on_close()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except ClientDisconnect:
            pass
        finally:
            # The body may stop anywhere — never started, parked on a yield, or cut
            # mid-await — so the response settles the ledger too; a row already booked
            # from inside the body is left alone. Synchronous, like the release below.
            self._on_settle()
            self._release_once()
            with CancelScope(shield=True):
                await self._close_once()


class LlmProxyService:
    """Gateway slot ``app.state.llm_proxy`` implementing ADR-004 metering & quota."""

    def __init__(
        self,
        settings: Settings,
        store: LlmUsageStore | None,
        preset_manager: PresetManager,
        gateway_secret: bytes,
        http_client: httpx.AsyncClient,
        *,
        secrets: Callable[[str], str | None] | None = None,
        state_store: StateStore | None = None,
        preset_cache_ttl: float = 5.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._preset_manager = preset_manager
        self._secret = gateway_secret
        self._http = http_client
        self._secrets = secrets if secrets is not None else os.environ.get
        self._state_store = state_store
        self._preset_cache_ttl = preset_cache_ttl
        self._clock = clock or time.monotonic
        self._preset_generation = 0
        self._preset_cache: dict[str, tuple[LlmUpstreamConfig, float]] = {}
        self._active_streams = 0

    @property
    def metering_enabled(self) -> bool:
        """Whether forwarded requests are quota-checked and booked. Forwarding itself never turns off."""
        return self._settings.llm_metering_enabled

    @property
    def internal_base_url(self) -> str:
        return self._settings.llm_internal_base_url

    @property
    def active_streams(self) -> int:
        return self._active_streams

    @property
    def store(self) -> LlmUsageStore | None:
        return self._store

    def attach_store(self, store: LlmUsageStore) -> None:
        self._store = store

    def _require_store(self) -> LlmUsageStore:
        if self._store is None:
            raise RuntimeError("llm usage store not initialized")
        return self._store

    async def get_user_quota_status(self, user_id: str, role: str) -> dict[str, object]:
        store = self._require_store()
        effective = await store.get_effective_quota(user_id, role)
        daily_used, monthly_used = await store.get_usage_totals(user_id)
        return {
            "metering_enabled": self.metering_enabled,
            "daily_used": daily_used,
            "daily_limit_tokens": effective.daily_limit_tokens,
            "monthly_used": monthly_used,
            "monthly_limit_tokens": effective.monthly_limit_tokens,
            "daily_source": effective.daily_source,
            "monthly_source": effective.monthly_source,
        }

    async def verify_internal_request(
        self,
        *,
        source_ip: str | None,
        bearer_token: str | None,
        runtime: RuntimeBackend | None,
    ) -> tuple[LlmTokenClaims | None, JSONResponse | None]:
        """Dual-verify virtual LLM token + running container source IP / role / shell_id."""
        if runtime is None:
            return None, _openai_error(
                503,
                "runtime unavailable",
                err_type="service_unavailable",
                code="runtime_unavailable",
            )

        claims = parse_and_verify_llm_token(self._secret, bearer_token)
        if claims is None:
            return None, _openai_error(
                401,
                "invalid or missing virtual LLM token",
                err_type="authentication_error",
                code="invalid_api_key",
            )

        client_ip = normalize_ip(source_ip)
        if client_ip is None:
            return None, _openai_error(
                403,
                "missing or invalid source ip",
                err_type="permission_error",
                code="forbidden",
            )

        if claims.source_type == "user":
            identity = await runtime.get_container_identity(claims.user_id)
        else:
            resolver = getattr(runtime, "get_template_container_identity", None)
            identity = await resolver(claims.role) if callable(resolver) else None

        if identity is None:
            return None, _openai_error(
                403,
                "no running container matches token identity",
                err_type="permission_error",
                code="forbidden",
            )
        container_ip = normalize_ip(identity.ip_address)
        if container_ip is None or container_ip != client_ip:
            return None, _openai_error(
                403,
                "source ip mismatch",
                err_type="permission_error",
                code="forbidden",
            )
        if (
            identity.source_type != claims.source_type
            or identity.role != claims.role
            or identity.shell_id != claims.shell_id
        ):
            return None, _openai_error(
                403,
                "container shell identity mismatch",
                err_type="permission_error",
                code="forbidden",
            )
        return claims, None

    def invalidate_preset_cache(self, role: str | None = None) -> None:
        """Drop cached upstream URL/key entries immediately after a preset publish or rollback."""
        self._preset_generation += 1
        if role is None:
            self._preset_cache.clear()
        else:
            self._preset_cache.pop(role, None)

    def _blocked_upstream_targets(self) -> tuple[set[str], set[tuple[str, int]]]:
        blocked_hosts: set[str] = set()
        if self._settings.docker_host:
            docker_host_parts = urlsplit(self._settings.docker_host)
            if docker_host_parts.hostname:
                blocked_hosts.add(docker_host_parts.hostname.lower())
        blocked_netlocs: set[tuple[str, int]] = set()
        gw_parts = urlsplit(self._settings.internal_gateway_url)
        if gw_parts.hostname:
            gw_port = (
                gw_parts.port
                if gw_parts.port is not None
                else (443 if gw_parts.scheme == "https" else 80)
            )
            blocked_netlocs.add((gw_parts.hostname.lower(), gw_port))
        return blocked_hosts, blocked_netlocs

    def validate_upstream_target(self, *, base_url: str, api_key_env: str) -> str:
        """Validate ``api_key_env`` and ``base_url`` against control-plane targets."""
        if not is_allowed_llm_api_key_env(api_key_env):
            raise ValueError("api_key_env must start with OPENHARNESS_LLM_ or LLM_API_KEY")
        blocked_hosts, blocked_netlocs = self._blocked_upstream_targets()
        return validate_llm_base_url(
            base_url,
            extra_blocked_hosts=blocked_hosts,
            extra_blocked_netlocs=blocked_netlocs,
        )

    def list_api_key_envs(self, *, extra_names: Sequence[str] = ()) -> list[dict[str, object]]:
        """List allowed LLM secret env variable names and whether each is populated (never values)."""
        candidates = {
            name for name in os.environ if is_allowed_llm_api_key_env(name)
        } | {"OPENHARNESS_LLM_SUBKEY"}
        for name in extra_names:
            if is_allowed_llm_api_key_env(name):
                candidates.add(name)
        return [
            {
                "name": name,
                "configured": bool((self._secrets(name) or "").strip()),
            }
            for name in sorted(candidates)
        ]

    async def probe_upstream_models(
        self,
        *,
        base_url: str,
        api_key_env: str,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Test connectivity to ``{base_url}/models`` using the gateway-side env key."""
        safe_base_url = self.validate_upstream_target(base_url=base_url, api_key_env=api_key_env)
        real_key = (self._secrets(api_key_env) or "").strip()
        if not real_key:
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": 0,
                "error": f"环境变量 {api_key_env} 未设置或为空",
                "models": [],
            }

        target_url = f"{safe_base_url.rstrip('/')}/models"
        effective_timeout = min(timeout, self._settings.llm_upstream_timeout_seconds)
        started_mono = time.monotonic()
        raw_body = bytearray()
        status_code = 0
        try:
            async with self._http.stream(
                "GET",
                target_url,
                headers={
                    "authorization": f"Bearer {real_key}",
                    "accept": "application/json",
                },
                timeout=effective_timeout,
            ) as resp:
                status_code = resp.status_code
                latency_ms = max(0, int((time.monotonic() - started_mono) * 1000))
                if status_code in {401, 403}:
                    return {
                        "ok": False,
                        "status_code": status_code,
                        "latency_ms": latency_ms,
                        "error": f"鉴权失败（HTTP {status_code}），请检查环境变量 {api_key_env} 对应的密钥",
                        "models": [],
                    }
                if status_code in {404, 405}:
                    return {
                        "ok": False,
                        "status_code": status_code,
                        "latency_ms": latency_ms,
                        "error": f"上游已连通，但未开放 /models 接口（HTTP {status_code}），请手动填写模型列表",
                        "models": [],
                    }
                if not 200 <= status_code < 300:
                    return {
                        "ok": False,
                        "status_code": status_code,
                        "latency_ms": latency_ms,
                        "error": f"上游返回异常状态（HTTP {status_code}）",
                        "models": [],
                    }

                raw_cl = resp.headers.get("content-length")
                if raw_cl is not None:
                    try:
                        if int(raw_cl.strip()) > MAX_PROBE_RESPONSE_BYTES:
                            return {
                                "ok": False,
                                "status_code": status_code,
                                "latency_ms": latency_ms,
                                "error": f"上游 /models 响应过大（超过 {MAX_PROBE_RESPONSE_BYTES // (1024 * 1024)} MiB），请检查上游地址是否正确",
                                "models": [],
                            }
                    except ValueError:
                        pass

                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    raw_body.extend(chunk)
                    if len(raw_body) > MAX_PROBE_RESPONSE_BYTES:
                        return {
                            "ok": False,
                            "status_code": status_code,
                            "latency_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
                            "error": f"上游 /models 响应过大（超过 {MAX_PROBE_RESPONSE_BYTES // (1024 * 1024)} MiB），请检查上游地址是否正确",
                            "models": [],
                        }
        except httpx.TimeoutException:
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
                "error": "连接或等待上游超时",
                "models": [],
            }
        except httpx.HTTPError:
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
                "error": "无法连接上游地址，请检查网络或 URL",
                "models": [],
            }

        latency_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        try:
            payload = json.loads(bytes(raw_body).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            payload = None
        models = _parse_probe_models(payload)
        if models is None:
            return {
                "ok": False,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "error": "上游 /models 返回格式不是标准 OpenAI 模型列表",
                "models": [],
            }
        return {
            "ok": True,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "error": None,
            "models": models,
        }

    async def _resolve_upstream(self, role: str) -> tuple[str, str]:
        now = self._clock()
        cached = self._preset_cache.get(role)
        cfg: LlmUpstreamConfig | None = None
        if cached is not None:
            entry, expires_at = cached
            if now < expires_at:
                cfg = entry
            else:
                self._preset_cache.pop(role, None)

        if cfg is None:
            generation = self._preset_generation
            try:
                loaded = await asyncio.to_thread(self._preset_manager.load, role)
            except (PresetLoadError, ValueError) as exc:
                raise UpstreamConfigError(f"failed to load preset for role {role}") from exc
            cfg = LlmUpstreamConfig(
                base_url=loaded.preset.llm.base_url,
                api_key_env=loaded.preset.llm.api_key_env,
            )
            # A publish may have invalidated this read while the worker was running.
            if self._preset_cache_ttl > 0 and generation == self._preset_generation:
                self._preset_cache[role] = (cfg, now + self._preset_cache_ttl)

        try:
            safe_base_url = self.validate_upstream_target(
                base_url=cfg.base_url,
                api_key_env=cfg.api_key_env,
            )
        except ValueError as exc:
            raise UpstreamConfigError(f"disallowed upstream config for role {role}: {exc}") from exc

        api_key = self._secrets(cfg.api_key_env)
        if not api_key:
            raise UpstreamConfigError(f"upstream API key env {cfg.api_key_env} is unset")
        return safe_base_url, api_key

    async def _read_request_body(self, request: Request) -> bytes | Response:
        raw_cl = request.headers.get("content-length")
        if raw_cl is not None:
            try:
                length = int(raw_cl.strip())
            except ValueError:
                return _openai_error(
                    400, "invalid content-length", err_type="invalid_request_error", code="invalid_request"
                )
            if length < 0:
                return _openai_error(
                    400, "invalid content-length", err_type="invalid_request_error", code="invalid_request"
                )
            if length > self._settings.max_body_bytes:
                return _openai_error(
                    413, "payload too large", err_type="invalid_request_error", code="payload_too_large"
                )

        max_bytes = self._settings.max_body_bytes
        buf = bytearray()
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    return _openai_error(
                        413,
                        "payload too large",
                        err_type="invalid_request_error",
                        code="payload_too_large",
                    )
                buf.extend(chunk)
        except ClientDisconnect:
            return Response(status_code=499)
        return bytes(buf)

    async def forward(
        self,
        request: Request,
        subpath: str,
        runtime: RuntimeBackend | None,
    ) -> Response:
        """Authenticate, enforce quota, and stream-forward one OpenAI-compatible request.

        With metering off no row is booked and no quota applies; everything
        else, the token and source checks included, is the same.
        """
        if not subpath or "\\" in subpath or ".." in subpath.split("/"):
            return _openai_error(
                400, "invalid upstream path", err_type="invalid_request_error", code="invalid_path"
            )

        source_ip = request.client.host if request.client is not None else None
        bearer = _extract_bearer(request.headers.get("authorization"))
        claims, denial = await self.verify_internal_request(
            source_ip=source_ip,
            bearer_token=bearer,
            runtime=runtime,
        )
        if denial is not None:
            return denial
        assert claims is not None

        body_or_error = await self._read_request_body(request)
        if isinstance(body_or_error, Response):
            return body_or_error
        raw_body = body_or_error

        store = self._store if self.metering_enabled else None
        if request.method.upper() == "POST" and claims.source_type == "user" and store is not None:
            quota = await store.check_quota(claims.user_id, claims.role)
            if not quota.allowed:
                return _quota_exceeded_response(quota)

        try:
            upstream_base_url, real_api_key = await self._resolve_upstream(claims.role)
        except UpstreamConfigError as exc:
            logger.warning("llm proxy upstream config error role=%s: %s", claims.role, exc)
            return _openai_error(
                502,
                "upstream LLM configuration unavailable",
                err_type="upstream_error",
                code="upstream_unavailable",
            )

        forward_body, requested_model = prepare_llm_request_body(
            request.method, subpath, raw_body
        )
        expect_usage = request.method.upper() == "POST" and is_completion_path(subpath)
        clean_subpath = subpath.lstrip("/")
        target_url = f"{upstream_base_url.rstrip('/')}/{clean_subpath}"
        raw_query = request.scope.get("query_string") or b""
        if raw_query:
            target_url = f"{target_url}?{raw_query.decode('latin-1')}"

        upstream_headers = _build_upstream_headers(request, real_api_key=real_api_key)
        content: bytes | None = forward_body if forward_body != b"" else None
        req = self._http.build_request(
            request.method,
            target_url,
            headers=upstream_headers,
            content=content,
        )

        started_mono = time.monotonic()
        self._active_streams += 1
        handed_off = False
        upstream_resp: httpx.Response | None = None
        try:
            try:
                upstream_resp = await self._http.send(req, stream=True)
            except httpx.HTTPError as exc:
                logger.warning(
                    "llm upstream request error user=%s role=%s exc=%s",
                    claims.user_id,
                    claims.role,
                    type(exc).__name__,
                )
                return _openai_error(
                    502,
                    "upstream LLM unavailable",
                    err_type="upstream_error",
                    code="upstream_unavailable",
                )

            content_type = upstream_resp.headers.get("content-type", "").lower()
            is_sse = "text/event-stream" in content_type and "content-length" not in upstream_resp.headers
            raw_headers, content_encoding = _filter_response_headers(upstream_resp, is_sse=is_sse)
            compressed = content_encoding not in {"", "identity"}

            async def _preconsumed_iter() -> AsyncIterator[bytes]:
                if upstream_resp.content:
                    yield upstream_resp.content

            if upstream_resp.is_stream_consumed:
                source_iter: AsyncIterator[bytes] = _preconsumed_iter()
            else:
                source_iter = (
                    upstream_resp.aiter_bytes() if compressed else upstream_resp.aiter_raw()
                )
            tap: SseUsageTap | JsonUsageTap = SseUsageTap() if is_sse else JsonUsageTap()
            ledger = _StreamLedger()

            def _release_stream() -> None:
                self._active_streams = max(0, self._active_streams - 1)

            async def _close_upstream() -> None:
                await upstream_resp.aclose()

            def _settle(completed: bool) -> None:
                """Book exactly one ledger row for this request.

                Synchronous on purpose: it runs from ``finally`` blocks under
                cancellation, where an ``await`` could be cut off halfway.
                """
                if ledger.settled:
                    return
                ledger.settled = True
                if store is None or request.method.upper() != "POST":
                    return
                tap.finish()
                usage = tap.usage
                if usage is not None:
                    # Figures in hand: booked in full even if the tail of the answer was cut.
                    status_code = upstream_resp.status_code
                elif not completed:
                    status_code = (
                        UNMETERED_UPSTREAM_STATUS
                        if ledger.upstream_failed
                        else UNMETERED_CLIENT_STATUS
                    )
                elif expect_usage and 200 <= upstream_resp.status_code < 300:
                    # Answered in full, yet no usage figure came back.
                    status_code = UNMETERED_UPSTREAM_STATUS
                else:
                    return
                latency_ms = max(0, int((time.monotonic() - started_mono) * 1000))
                store.enqueue_usage(
                    UsageRecord(
                        user_id=claims.user_id,
                        role=claims.role,
                        source_type=claims.source_type,
                        model=tap.model or requested_model or "unknown",
                        prompt_tokens=usage.prompt_tokens if usage else 0,
                        completion_tokens=usage.completion_tokens if usage else 0,
                        cached_tokens=usage.cached_tokens if usage else 0,
                        total_tokens=usage.total_tokens if usage else 0,
                        latency_ms=latency_ms,
                        status_code=status_code,
                    )
                )

            def _settle_interrupted() -> None:
                _settle(completed=False)

            async def _stream_body() -> AsyncIterator[bytes]:
                completed = False
                try:
                    async for chunk in source_iter:
                        if not chunk:
                            continue
                        if store is not None:
                            tap.feed(chunk)
                        if claims.source_type == "user" and self._state_store is not None:
                            await self._state_store.touch(claims.user_id)
                        yield chunk
                    completed = True
                except httpx.HTTPError as exc:
                    ledger.upstream_failed = True
                    logger.warning(
                        "llm upstream stream interrupted user=%s exc=%s",
                        claims.user_id,
                        type(exc).__name__,
                    )
                    raise RuntimeError("upstream LLM stream interrupted") from None
                finally:
                    _settle(completed)

            response = _LlmStreamingResponse(
                _stream_body(),
                status_code=upstream_resp.status_code,
                raw_headers=raw_headers,
                on_settle=_settle_interrupted,
                on_release=_release_stream,
                on_close=_close_upstream,
            )
            handed_off = True
            return response
        finally:
            if not handed_off:
                self._active_streams = max(0, self._active_streams - 1)
                if upstream_resp is not None:
                    with CancelScope(shield=True):
                        try:
                            await upstream_resp.aclose()
                        except Exception:  # noqa: BLE001
                            pass

    async def aclose(self) -> None:
        if self._store is None:
            return
        budget = self._settings.llm_usage_flush_timeout_seconds
        deadline = time.monotonic() + budget
        # A stream cut at the drain deadline books its row while it unwinds, and uvicorn
        # starts that right before the lifespan. Let those rows land before the flush
        # takes its snapshot, inside the same budget.
        try:
            async with asyncio.timeout(budget):
                while self._active_streams:
                    await asyncio.sleep(0.01)
        except TimeoutError:
            logger.warning(
                "llm usage flush started with %s stream(s) still unwinding; their rows may be lost",
                self._active_streams,
            )
        await self._store.flush(timeout=max(0.0, deadline - time.monotonic()))


def _quota_exceeded_response(quota: QuotaCheckResult) -> JSONResponse:
    period_label = "今日" if quota.exceeded_period == "daily" else "本月"
    message = (
        f"{period_label} Token 配额已用尽（已用 {quota.used_tokens} / "
        f"上限 {quota.limit_tokens}），请等待周期重置或联系管理员调整配额。"
    )
    return _openai_error(
        429,
        message,
        err_type="insufficient_quota",
        code="insufficient_quota",
    )


def _build_upstream_headers(request: Request, *, real_api_key: str) -> list[tuple[str, str]]:
    raw_items = request.headers.items()
    skip = _HOP_BY_HOP | _STRIP_REQUEST_HEADERS | _connection_tokens(list(raw_items))
    out: list[tuple[str, str]] = []
    for raw_key, raw_val in request.scope.get("headers", []):
        lower = raw_key.decode("latin-1").lower()
        if lower in skip or lower.startswith("x-forwarded-") or lower.startswith("x-auth-request-"):
            continue
        out.append((lower, raw_val.decode("latin-1")))
    out.append(("authorization", f"Bearer {real_api_key}"))
    out.append(("accept-encoding", "identity"))
    return out


def _filter_response_headers(
    upstream_resp: httpx.Response,
    *,
    is_sse: bool,
) -> tuple[list[tuple[bytes, bytes]], str]:
    items = upstream_resp.headers.multi_items()
    skip = _HOP_BY_HOP | _connection_tokens(items)
    content_encoding = ""
    for name, value in items:
        if name.lower() == "content-encoding":
            content_encoding = value.strip().lower()
    compressed = content_encoding not in {"", "identity"}

    filtered: list[tuple[bytes, bytes]] = []
    has_cache_control = False
    for name, value in items:
        lower = name.lower()
        if lower in skip:
            continue
        if is_sse and lower == "x-accel-buffering":
            continue
        if compressed and lower in {"content-encoding", "content-length"}:
            continue
        if lower == "cache-control":
            has_cache_control = True
        filtered.append((lower.encode("latin-1"), value.encode("latin-1")))
    if is_sse:
        filtered.append((b"x-accel-buffering", b"no"))
        if not has_cache_control:
            filtered.append((b"cache-control", b"no-cache"))
    return filtered, content_encoding
