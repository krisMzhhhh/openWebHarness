"""Layer-11 offline acceptance: virtual LLM tokens, bypass SSE metering, quota governance, and drain."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import yaml
from docker.errors import NotFound
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.audit import AuditStore
from app.auth.base import AuthProvider, UserIdentity
from app.auth.llm_tokens import (
    LLM_TOKEN_PREFIX,
    derive_llm_token,
    parse_and_verify_llm_token,
)
from app.companion import resolve_gateway_secret
from app.config import LLM_TOKEN_ENV, Settings
from app.db.database import Database, create_database
from app.db.models import LlmUsageEvent
from app.llm_proxy import (
    UNMETERED_CLIENT_STATUS,
    UNMETERED_UPSTREAM_STATUS,
    JsonUsageTap,
    LlmProxyService,
    LlmUsageStore,
    SseUsageTap,
    UsageRecord,
    extract_usage,
    prepare_llm_request_body,
)
from app.main import create_app, redact_secrets
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.routes.portal import ensure_user_endpoint
from app.runtime.base import (
    SHELL_ID_LABEL,
    ContainerNetworkIdentity,
    Endpoint,
    ManagedContainer,
    RuntimeBackend,
)
from app.runtime.docker_backend import DockerBackend

IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
KEY_ENV = "OPENHARNESS_LLM_SUBKEY"
REAL_KEY = "sk-layer11-real-upstream-secret"
ORIGIN = {"origin": "https://portal.local"}


class _JsLoader(yaml.SafeLoader):
    pass


_JsLoader.add_constructor(
    "tag:yaml.org,2002:js", lambda loader, node: loader.construct_scalar(node)
)


class _StubAuth(AuthProvider):
    def __init__(self) -> None:
        self.users = {
            "alice": UserIdentity("alice", "alice", "default", False),
            "bob": UserIdentity("bob", "bob", "default", False),
            "admin": UserIdentity("admin", "admin", "admin", True),
        }

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        if password != "secret":
            return None
        return self.users.get(username)

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        return self.users.get(user_id)


class _FakeNetworkRuntime(RuntimeBackend):
    def __init__(self) -> None:
        self.identities: dict[str, ContainerNetworkIdentity] = {}
        self.template_identities: dict[str, ContainerNetworkIdentity] = {}
        self.endpoints: dict[str, Endpoint] = {}

    async def ensure_running(self, user_id: str, *, role: str, spec: Any) -> Endpoint:
        return self.endpoints[user_id]

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        return self.endpoints.get(user_id)

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        return self.endpoints.get(user_id)

    async def get_container_identity(self, user_id: str) -> ContainerNetworkIdentity | None:
        return self.identities.get(user_id)

    async def get_template_container_identity(self, role: str) -> ContainerNetworkIdentity | None:
        return self.template_identities.get(role)

    async def read_tail_logs(self, user_id: str, lines: int = 2000) -> str:
        return ""

    async def stop(self, user_id: str) -> None:
        self.endpoints.pop(user_id, None)
        self.identities.pop(user_id, None)

    async def remove(self, user_id: str) -> None:
        return None

    async def list_managed(self) -> list[ManagedContainer]:
        return []

    async def ping(self) -> None:
        return None


class _FakeVolume:
    def __init__(self, name: str, labels: dict[str, str] | None) -> None:
        self.name = name
        self.labels = labels or {}


class _FakeImage:
    def __init__(self, image_id: str) -> None:
        self.id = image_id


class _FakeNetwork:
    def __init__(self, network_id: str) -> None:
        self.id = network_id


class _FakeContainer:
    def __init__(
        self,
        engine: _FakeNetworkEngine,
        name: str,
        image: str,
        labels: dict[str, str],
        kwargs: dict[str, Any],
        ip_address: str,
    ) -> None:
        self.engine = engine
        self.name = name
        self.kwargs = kwargs
        self.ip_address = ip_address
        self.attrs: dict[str, Any] = {
            "Id": f"{engine.next_id():064x}",
            "Name": f"/{name}",
            "Image": engine.image_id,
            "Config": {"Image": image, "Labels": dict(labels), "Env": kwargs.get("environment", {})},
            "State": {"Status": "created", "Running": False, "ExitCode": 0},
            "NetworkSettings": {"Networks": {}, "Ports": {}},
        }

    def start(self) -> None:
        self.attrs["State"] = {"Status": "running", "Running": True, "ExitCode": 0}
        net = self.kwargs.get("network") or "openharness"
        self.attrs["NetworkSettings"] = {
            "Networks": {net: {"IPAddress": self.ip_address, "NetworkID": self.engine.network_id}},
            "Ports": {},
        }

    def stop(self, *, timeout: int = 10) -> None:
        self.attrs["State"] = {"Status": "exited", "Running": False, "ExitCode": 0}
        # Like the daemon: the address goes back, the network stays.
        networks = {
            name: {"IPAddress": "", "NetworkID": entry["NetworkID"]}
            for name, entry in self.attrs["NetworkSettings"]["Networks"].items()
        }
        self.attrs["NetworkSettings"] = {"Networks": networks, "Ports": {}}

    def remove(self, *, v: bool = False, force: bool = False) -> None:
        self.engine.containers_store.pop(self.name, None)

    def logs(self, **_kwargs: object) -> bytes:
        return b"dsh web: http://127.0.0.1:3080/?token=fake-launch-token\n"


class _FakeContainers:
    def __init__(self, engine: _FakeNetworkEngine) -> None:
        self._engine = engine

    def get(self, name: str) -> _FakeContainer:
        c = self._engine.containers_store.get(name)
        if c is None:
            raise NotFound(f"no such container {name}")
        return c

    def create(self, image: str, **kwargs: Any) -> _FakeContainer:
        name = kwargs["name"]
        ip = self._engine.alloc_ip(name)
        c = _FakeContainer(self._engine, name, image, kwargs.get("labels", {}), kwargs, ip)
        self._engine.containers_store[name] = c
        return c

    def list(self, **_kwargs: Any) -> list[_FakeContainer]:
        return list(self._engine.containers_store.values())


class _FakeVolumes:
    def __init__(self, engine: _FakeNetworkEngine) -> None:
        self._engine = engine

    def get(self, name: str) -> _FakeVolume:
        v = self._engine.volumes_store.get(name)
        if v is None:
            raise NotFound(f"no such volume {name}")
        return v

    def create(self, *, name: str, labels: dict[str, str] | None = None) -> _FakeVolume:
        v = _FakeVolume(name, labels)
        self._engine.volumes_store[name] = v
        return v


class _FakeImages:
    def __init__(self, engine: _FakeNetworkEngine) -> None:
        self._engine = engine

    def get(self, name: str) -> _FakeImage:
        return _FakeImage(self._engine.image_id)


class _FakeNetworks:
    def __init__(self, engine: _FakeNetworkEngine) -> None:
        self._engine = engine

    def get(self, name: str) -> _FakeNetwork:
        return _FakeNetwork(self._engine.network_id)


class _FakeClient:
    def __init__(self, engine: _FakeNetworkEngine) -> None:
        self.containers = _FakeContainers(engine)
        self.volumes = _FakeVolumes(engine)
        self.images = _FakeImages(engine)
        self.networks = _FakeNetworks(engine)

    def close(self) -> None:
        return None


class _FakeNetworkEngine:
    def __init__(self) -> None:
        self.image_id = "sha256:layer11-dsh"
        self.network_id = "net-1"
        self.containers_store: dict[str, _FakeContainer] = {}
        self.volumes_store: dict[str, _FakeVolume] = {}
        self._seq = 0
        self._ip_counter = 20

    def next_id(self) -> int:
        self._seq += 1
        return self._seq

    def alloc_ip(self, name: str) -> str:
        self._ip_counter += 1
        return f"172.19.0.{self._ip_counter}"

    def client(self, timeout: float) -> _FakeClient:
        return _FakeClient(self)


class _Clock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: int) -> None:
        self.now += timedelta(**kwargs)


class _MockUpstreamTransport(httpx.AsyncBaseTransport):
    """Programmable async upstream transport recording requests and supporting streaming / cancel."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.handler: Any = None
        self.stream_closed_events: list[asyncio.Event] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = request.content
        self.requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": body,
            }
        )
        assert self.handler is not None
        return await self.handler(request, body)


class _StreamWithCloseHook(httpx.AsyncByteStream):
    def __init__(
        self,
        agen: AsyncIterator[bytes],
        closed_event: asyncio.Event,
    ) -> None:
        self._agen = agen
        self._closed_event = closed_event

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._agen:
            yield chunk

    async def aclose(self) -> None:
        self._closed_event.set()
        aclose = getattr(self._agen, "aclose", None)
        if callable(aclose):
            await aclose()


def _write_presets(presets_dir: Path) -> Path:
    for role in ("default", "admin"):
        role_dir = presets_dir / role
        skills_dir = role_dir / "skills" / "demo"
        skills_dir.mkdir(parents=True, exist_ok=True)
        (skills_dir / "SKILL.md").write_text("---\nname: demo\ndescription: demo\n---\n# Demo\n", encoding="utf-8")
        (role_dir / "preset.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": role,
                    "display_name": role.title(),
                    "image": IMAGE,
                    "skills_dir": "skills",
                    "llm": {
                        "route": "lan-gateway",
                        "display_name": "LAN Model Gateway",
                        "api": "openai-completions",
                        "base_url": "http://llm-upstream.internal:8000/v1",
                        "api_key_env": KEY_ENV,
                        "models": [
                            {
                                "id": "deepseek-v3",
                                "name": "DeepSeek V3",
                                "context_window": 65536,
                                "max_tokens": 8192,
                            }
                        ],
                    },
                    "default_provider": "lan-gateway",
                    "default_model": "deepseek-v3",
                    "mcp_servers": [],
                    "plugin_registry": "http://127.0.0.1:4873",
                    "plugin_index_url": "http://127.0.0.1:4873/index.json",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
    return presets_dir


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    fields: dict[str, Any] = {
        "data_dir": tmp_path,
        "cookie_secure": True,
        "public_origin": "https://portal.local",
        "gateway_secret": "layer11-unit-test-secret-0123456789",
    }
    fields.update(overrides)
    return Settings(**fields)


def _client_with_ip(app: Any, client_ip: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, client=(client_ip, 54321)),
        base_url="http://gateway:8080",
    )


@asynccontextmanager
async def _login_client(app: Any, username: str) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://portal.local") as client:
        resp = await client.post(
            "/login",
            json={"id_number": username, "password": "secret"},
            headers=ORIGIN,
        )
        assert resp.status_code == 200
        yield client


# ---------------------------------------------------------------------------
# 1. Token derivation, verification & redaction
# ---------------------------------------------------------------------------


def test_virtual_llm_token_roundtrip_tamper_and_redaction() -> None:
    secret = b"0123456789abcdef0123456789abcdef"
    shell_id = "a1b2c3d4e5f60718"
    token = derive_llm_token(
        secret,
        user_id="alice",
        role="default",
        source_type="user",
        shell_id=shell_id,
    )
    assert token.startswith(LLM_TOKEN_PREFIX)

    claims = parse_and_verify_llm_token(secret, token)
    assert claims is not None
    assert claims.user_id == "alice"
    assert claims.role == "default"
    assert claims.source_type == "user"
    assert claims.shell_id == shell_id

    tpl_token = derive_llm_token(
        secret,
        user_id="template-default",
        role="default",
        source_type="template",
        shell_id=shell_id,
    )
    tpl_claims = parse_and_verify_llm_token(secret, tpl_token)
    assert tpl_claims is not None
    assert tpl_claims.source_type == "template"

    # Tampering any segment or using wrong secret fails verification
    parts = token.split(".")
    assert len(parts) == 6
    for idx, replacement in ((1, "template"), (2, "bob"), (3, "admin"), (4, "ffffffffffffffff"), (5, "0" * 64)):
        tampered = list(parts)
        tampered[idx] = replacement
        assert parse_and_verify_llm_token(secret, ".".join(tampered)) is None
    assert parse_and_verify_llm_token(b"wrong-secret-0123456789abcdef012", token) is None
    assert parse_and_verify_llm_token(secret, None) is None
    assert parse_and_verify_llm_token(secret, "sk-not-a-virtual-token") is None

    # Redaction hides owhl_ tokens
    log_line = f"Authorization: Bearer {token} token={token}"
    cleaned = redact_secrets(log_line)
    assert token not in cleaned
    assert "[REDACTED]" in cleaned


# ---------------------------------------------------------------------------
# 2. Usage extraction, conditional include_usage & SSE tap
# ---------------------------------------------------------------------------


def test_usage_extraction_and_conditional_include_usage() -> None:
    # OpenAI cached details
    u1 = extract_usage(
        {
            "prompt_tokens": 1234,
            "completion_tokens": 56,
            "total_tokens": 1290,
            "prompt_tokens_details": {"cached_tokens": 100},
        }
    )
    assert u1 is not None
    assert (u1.prompt_tokens, u1.completion_tokens, u1.cached_tokens, u1.total_tokens) == (
        1234,
        56,
        100,
        1290,
    )

    # DeepSeek cache hit field + missing total_tokens
    u2 = extract_usage(
        {
            "prompt_tokens": 500,
            "completion_tokens": 25,
            "prompt_cache_hit_tokens": 300,
        }
    )
    assert u2 is not None
    assert (u2.prompt_tokens, u2.completion_tokens, u2.cached_tokens, u2.total_tokens) == (
        500,
        25,
        300,
        525,
    )
    assert extract_usage({}) is None
    assert extract_usage({"prompt_tokens": True}) is None

    # DSH already sends stream_options.include_usage -> body untouched byte-for-byte
    dsh_raw = b'{"model":"deepseek-v3","stream":true,"stream_options":{"include_usage":true},"messages":[]}'
    out_raw, model = prepare_llm_request_body("POST", "chat/completions", dsh_raw)
    assert out_raw is dsh_raw
    assert model == "deepseek-v3"

    # Missing stream_options when stream=true -> injected
    no_opt_raw = b'{"model":"deepseek-v3","stream":true,"messages":[]}'
    patched_raw, model2 = prepare_llm_request_body("POST", "chat/completions", no_opt_raw)
    assert model2 == "deepseek-v3"
    assert json.loads(patched_raw)["stream_options"] == {"include_usage": True}

    # include_usage explicitly false -> forced back on; opting out is not allowed
    opt_out_raw = (
        b'{"model":"deepseek-v3","stream":true,"stream_options":{"include_usage":false},"messages":[]}'
    )
    patched_opt_out, _ = prepare_llm_request_body("POST", "chat/completions", opt_out_raw)
    assert json.loads(patched_opt_out)["stream_options"]["include_usage"] is True

    # stream=false -> untouched
    sync_raw = b'{"model":"deepseek-v3","stream":false,"messages":[]}'
    out_sync, _ = prepare_llm_request_body("POST", "chat/completions", sync_raw)
    assert out_sync is sync_raw

    # SseUsageTap handles UTF-8 split across chunks and null intermediate usage
    tap = SseUsageTap()
    sse_parts = [
        b'data: {"id":"1","model":"deepseek-v3","choices":[{"delta":{"content":"\xe4\xb8',
        b'\xad\xe6\x96\x87"}}],"usage":null}\n\n',
        b'data: {"id":"1","model":"deepseek-v3","choices":[],"usage":{"prompt_tokens":120,"completion_tokens":30,"total_tokens":150,"prompt_tokens_details":{"cached_tokens":40}}}\n\n',
        b"data: [DONE]\n\n",
    ]
    for part in sse_parts:
        tap.feed(part)
    tap.finish()
    assert tap.model == "deepseek-v3"
    assert tap.usage is not None
    assert (tap.usage.prompt_tokens, tap.usage.completion_tokens, tap.usage.cached_tokens, tap.usage.total_tokens) == (
        120,
        30,
        40,
        150,
    )

    jtap = JsonUsageTap()
    jtap.feed(b'{"model":"deepseek-v3","usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}')
    jtap.finish()
    assert jtap.model == "deepseek-v3"
    assert jtap.usage is not None and jtap.usage.total_tokens == 15


# ---------------------------------------------------------------------------
# 3. Preset injection & zero real-key exposure in container env
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("metering", [True, False])
async def test_containers_only_ever_get_the_virtual_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metering: bool
) -> None:
    """The gateway's proxy is the only road to a model, whichever way the metering switch is set."""
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir, llm_metering_enabled=metering)
    secret = resolve_gateway_secret(cfg)
    engine = _FakeNetworkEngine()
    backend = DockerBackend(
        cfg,
        client_factory=engine.client,
        readiness=lambda _ep: asyncio.sleep(0, result=True),
        gateway_secret=secret,
    )
    app = create_app(
        cfg,
        auth=_StubAuth(),
        runtime=backend,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
    )
    async with app.router.lifespan_context(app):
        assert app.state.llm_proxy.metering_enabled is metering
        assert app.state.llm_proxy.internal_base_url == "http://gateway:8080/internal/llm/v1"
        await ensure_user_endpoint(app, UserIdentity("alice", "alice", "default", False))

    # The container's environment: the virtual token, never the real upstream key.
    container = engine.containers_store["dsh-user-alice"]
    env = container.kwargs["environment"]
    assert KEY_ENV not in env
    assert REAL_KEY not in json.dumps(env)
    assert env[LLM_TOKEN_ENV].startswith(LLM_TOKEN_PREFIX)
    claims = parse_and_verify_llm_token(secret, env[LLM_TOKEN_ENV])
    assert claims is not None
    assert claims.user_id == "alice"
    assert claims.role == "default"
    assert claims.shell_id == container.kwargs["labels"][SHELL_ID_LABEL]
    # On the shared network by name, with no port published.
    assert container.kwargs["network"] == "openharness"
    assert "ports" not in container.kwargs

    # The patch it runs with: the proxy and the token variable, not the preset's upstream.
    patch_text = (tmp_path / "rendered" / "users" / "alice" / "cordis.patch.yml").read_text(
        encoding="utf-8"
    )
    assert REAL_KEY not in patch_text
    assert "llm-upstream.internal" not in patch_text
    patch = yaml.load(patch_text, Loader=_JsLoader)
    llm_cfg = next(
        item["config"] for item in patch if isinstance(item, dict) and item.get("id") == "llm-pi-ai"
    )
    provider = llm_cfg["providers"]["lan-gateway"]
    assert provider["baseURL"] == "http://gateway:8080/internal/llm/v1"
    assert provider["apiKeyEnv"] == LLM_TOKEN_ENV


@pytest.mark.asyncio
async def test_metering_off_forwards_without_quota_or_ledger_rows(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``LLM_METERING_ENABLED=false`` turns off the ledger and the 429, and nothing else."""
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir, llm_metering_enabled=False)
    secret = resolve_gateway_secret(cfg)
    runtime = _FakeNetworkRuntime()
    runtime.identities["alice"] = ContainerNetworkIdentity(
        user_id="alice", ip_address="172.19.0.51", role="default", shell_id="aaaa1111bbbb2222", source_type="user"
    )

    upstream = _MockUpstreamTransport()

    async def _handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "sync-1",
                "model": "deepseek-v3",
                "usage": {"prompt_tokens": 60, "completion_tokens": 40, "total_tokens": 100},
            },
        )

    upstream.handler = _handler
    await database.migrate()
    store = LlmUsageStore(database)
    app = create_app(
        cfg,
        database=database,
        auth=_StubAuth(),
        runtime=runtime,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_proxy=LlmProxyService(
            cfg, store, PresetManager(presets_dir), secret, httpx.AsyncClient(transport=upstream)
        ),
    )
    alice_tok = derive_llm_token(
        secret, user_id="alice", role="default", source_type="user", shell_id="aaaa1111bbbb2222"
    )
    bob_tok = derive_llm_token(
        secret, user_id="bob", role="default", source_type="user", shell_id="aaaa1111bbbb2222"
    )
    auth = {"Authorization": f"Bearer {alice_tok}"}
    call = {"model": "deepseek-v3", "stream": False, "messages": []}
    completions = "/internal/llm/v1/chat/completions"

    async with app.router.lifespan_context(app):
        async with _login_client(app, "admin") as admin_client:
            # A quota the very first request blows through, were it enforced.
            put_role = await admin_client.put(
                "/api/admin/quotas/role/default",
                headers=ORIGIN,
                json={"daily_limit_tokens": 50, "monthly_limit_tokens": 50},
            )
            assert put_role.status_code == 200

        async with _login_client(app, "alice") as alice_page:
            quota = (await alice_page.get("/api/me/llm/quota")).json()
            assert quota["metering_enabled"] is False
            assert quota["daily_used"] == 0

        async with _client_with_ip(app, "172.19.0.51") as alice:
            for _ in range(3):
                response = await alice.post(completions, headers=auth, json=call)
                assert response.status_code == 200
                assert response.json()["usage"]["total_tokens"] == 100
            # Forwarded byte-for-byte in the gateway's name: upstream saw the real key.
            assert len(upstream.requests) == 3
            assert upstream.requests[0]["headers"]["authorization"] == f"Bearer {REAL_KEY}"

            # The switch turned off the ledger, not the lock on the door.
            anonymous = await alice.post(completions, json=call)
            assert anonymous.status_code == 401
            assert anonymous.json()["error"]["code"] == "invalid_api_key"
            foreign = await alice.post(completions, headers={"Authorization": f"Bearer {bob_tok}"}, json=call)
            assert foreign.status_code == 403
            assert len(upstream.requests) == 3

        # Nothing was booked, so nothing can add up to a quota either.
        await store.flush()
        async with database.session_factory() as session:
            assert (await session.scalars(select(LlmUsageEvent))).all() == []


# ---------------------------------------------------------------------------
# 4. Dual auth, SameOrigin exemption, SSE passthrough & restart survival
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_proxy_auth_sse_passthrough_and_gateway_restart_survival(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    secret = resolve_gateway_secret(cfg)
    engine = _FakeNetworkEngine()
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'openharness.db').as_posix()}"

    upstream = _MockUpstreamTransport()
    raw_sse_chunks = [
        b'data: {"id":"c1","model":"deepseek-v3","choices":[{"delta":{"content":"hello "}}]}\n\n',
        b": keepalive-comment\n\n",
        b'data: {"id":"c1","model":"deepseek-v3","choices":[{"delta":{"content":"\xe4\xb8',
        b'\x96\xe7\x95\x8c"}}],"usage":null}\n\n',
        b'data: {"id":"c1","model":"deepseek-v3","choices":[],"usage":{"prompt_tokens":1234,"completion_tokens":56,"total_tokens":1290,"prompt_tokens_details":{"cached_tokens":100}}}\n\n',
        b"data: [DONE]\n\n",
    ]

    async def _handler(request: httpx.Request, body: bytes) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [{"id": "deepseek-v3"}]})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache"},
            stream=_StreamWithCloseHook(
                _iter_bytes(raw_sse_chunks), asyncio.Event()
            ),
        )

    async def _iter_bytes(chunks: list[bytes]) -> AsyncIterator[bytes]:
        for ch in chunks:
            yield ch

    upstream.handler = _handler

    # App instance #1: launch alice & bob containers
    db1 = create_database(db_url)
    backend1 = DockerBackend(
        cfg,
        client_factory=engine.client,
        readiness=lambda _ep: asyncio.sleep(0, result=True),
        gateway_secret=secret,
    )
    app1 = create_app(
        cfg,
        database=db1,
        auth=_StubAuth(),
        runtime=backend1,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_http_client=httpx.AsyncClient(transport=upstream),
    )
    try:
        async with app1.router.lifespan_context(app1):
            await ensure_user_endpoint(app1, UserIdentity("alice", "alice", "default", False))
            await ensure_user_endpoint(app1, UserIdentity("bob", "bob", "default", False))
            alice_container = engine.containers_store["dsh-user-alice"]
            bob_container = engine.containers_store["dsh-user-bob"]
            alice_ip = alice_container.ip_address
            bob_ip = bob_container.ip_address
            alice_token = alice_container.kwargs["environment"][LLM_TOKEN_ENV]

            # SameOriginMiddleware: /internal/llm/v1/... exempt; /internal/../api/... blocked
            async with _client_with_ip(app1, alice_ip) as alice_client:
                # 1. Real SSE request (without include_usage -> gateway injects it)
                dsh_payload = {
                    "model": "deepseek-v3",
                    "stream": True,
                    "stream_options": {"include_usage": True},
                    "messages": [{"role": "user", "content": "hi"}],
                }
                raw_req_bytes = json.dumps(dsh_payload, separators=(",", ":")).encode("utf-8")
                resp = await alice_client.post(
                    "/internal/llm/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {alice_token}",
                        "Content-Type": "application/json",
                    },
                    content=raw_req_bytes,
                )
                assert resp.status_code == 200
                assert resp.headers.get("x-accel-buffering") == "no"
                assert resp.content == b"".join(raw_sse_chunks)

                # Upstream saw real API key and byte-for-byte identical body
                assert upstream.requests[-1]["headers"]["authorization"] == f"Bearer {REAL_KEY}"
                assert upstream.requests[-1]["body"] == raw_req_bytes

                # GET /models succeeds and logs 0 usage rows
                models_resp = await alice_client.get(
                    "/internal/llm/v1/models",
                    headers={"Authorization": f"Bearer {alice_token}"},
                )
                assert models_resp.status_code == 200

                # Missing / invalid token -> 401
                bad_tok = await alice_client.post(
                    "/internal/llm/v1/chat/completions",
                    headers={"Authorization": "Bearer wrong-token"},
                    content=raw_req_bytes,
                )
                assert bad_tok.status_code == 401
                assert bad_tok.json()["error"]["code"] == "invalid_api_key"

                # Path traversal -> SameOrigin 403
                trav = await alice_client.put(
                    "/internal/../api/admin/quotas/user/alice",
                    json={"daily_limit_tokens": 1},
                )
                assert trav.status_code == 403

            # Cross-container spoofing (even with real token and X-Forwarded-For) -> 403
            async with _client_with_ip(app1, bob_ip) as bob_client:
                spoofed = await bob_client.post(
                    "/internal/llm/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {alice_token}",
                        "X-Forwarded-For": alice_ip,
                    },
                    json={"model": "deepseek-v3", "stream": True, "messages": []},
                )
                assert spoofed.status_code == 403

            # Stale shell_id token -> 403
            stale_tok = derive_llm_token(
                secret,
                user_id="alice",
                role="default",
                source_type="user",
                shell_id="0000000000000000",
            )
            async with _client_with_ip(app1, alice_ip) as alice_client:
                stale_resp = await alice_client.post(
                    "/internal/llm/v1/chat/completions",
                    headers={"Authorization": f"Bearer {stale_tok}"},
                    json={"model": "deepseek-v3", "stream": True, "messages": []},
                )
                assert stale_resp.status_code == 403
    finally:
        await db1.dispose()

    # App instance #2 (simulates gateway restart): same DB & secret, unrebuilt container still works!
    db2 = create_database(db_url)
    backend2 = DockerBackend(
        cfg,
        client_factory=engine.client,
        readiness=lambda _ep: asyncio.sleep(0, result=True),
        gateway_secret=secret,
    )
    app2 = create_app(
        cfg,
        database=db2,
        auth=_StubAuth(),
        runtime=backend2,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_http_client=httpx.AsyncClient(transport=upstream),
    )
    try:
        async with app2.router.lifespan_context(app2):
            async with _client_with_ip(app2, alice_ip) as alice_client:
                resp2 = await alice_client.post(
                    "/internal/llm/v1/chat/completions",
                    headers={"Authorization": f"Bearer {alice_token}"},
                    json={"model": "deepseek-v3", "stream": True, "messages": []},
                )
                assert resp2.status_code == 200
                # Stream omitted stream_options -> gateway injected include_usage=True
                forwarded_json = json.loads(upstream.requests[-1]["body"])
                assert forwarded_json["stream_options"] == {"include_usage": True}

        # After lifespan shutdown, both turns (app1 + app2) must be flushed to SQLite
        async with db2.session_factory() as session:
            rows = (await session.scalars(select(LlmUsageEvent).order_by(LlmUsageEvent.id.asc()))).all()
        assert len(rows) == 2
        assert all(
            (r.user_id, r.role, r.source_type, r.model, r.prompt_tokens, r.completion_tokens, r.cached_tokens, r.total_tokens)
            == ("alice", "default", "user", "deepseek-v3", 1234, 56, 100, 1290)
            for r in rows
        )
    finally:
        await db2.dispose()


# ---------------------------------------------------------------------------
# 5. Quota governance (daily/monthly, precedence, PIT-021 429, pending race)
# ---------------------------------------------------------------------------


async def test_pending_usage_follows_the_same_day_and_month_as_persisted_usage(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await database.create_all()
    now = datetime(2026, 12, 1, 16, 5, tzinfo=timezone.utc)  # Dec 2 in UTC+8
    store = LlmUsageStore(database, clock=lambda: now, utc_offset_hours=8)
    ready = asyncio.Event()
    persist = store._persist_batch

    async def hold_batch(records: list[UsageRecord]) -> int:
        await ready.wait()
        return await persist(records)

    monkeypatch.setattr(store, "_persist_batch", hold_batch)
    for hour, tokens in ((25, 13), (1, 3), (0, 5)):
        store.enqueue_usage(UsageRecord(
            "alice", "default", "user", "m", 0, 0, 0, tokens, 10, 200, now - timedelta(hours=hour)
        ))
    try:
        assert await store.get_usage_totals("alice") == (5, 8)
    finally:
        ready.set()
        assert await store.flush() == 3
    assert await store.get_usage_totals("alice") == (5, 8)


@pytest.mark.asyncio
async def test_quota_governance_precedence_pit021_and_pending_race(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    secret = resolve_gateway_secret(cfg)
    clock = _Clock(datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc))
    runtime = _FakeNetworkRuntime()
    runtime.identities["alice"] = ContainerNetworkIdentity(
        user_id="alice", ip_address="172.19.0.51", role="default", shell_id="aaaa1111bbbb2222", source_type="user"
    )
    runtime.template_identities["default"] = ContainerNetworkIdentity(
        user_id="template-default", ip_address="172.19.0.99", role="default", shell_id="cccc3333dddd4444", source_type="template"
    )

    upstream = _MockUpstreamTransport()

    async def _sync_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "sync-1",
                "model": "deepseek-v3",
                "usage": {
                    "prompt_tokens": 60,
                    "completion_tokens": 40,
                    "total_tokens": 100,
                    "prompt_tokens_details": {"cached_tokens": 10},
                },
            },
        )

    upstream.handler = _sync_handler

    await database.migrate()
    store = LlmUsageStore(database, clock=clock)
    proxy_service = LlmProxyService(
        cfg,
        store,
        PresetManager(presets_dir),
        secret,
        httpx.AsyncClient(transport=upstream),
    )
    app = create_app(
        cfg,
        database=database,
        auth=_StubAuth(),
        runtime=runtime,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_proxy=proxy_service,
    )

    alice_tok = derive_llm_token(
        secret, user_id="alice", role="default", source_type="user", shell_id="aaaa1111bbbb2222"
    )
    tpl_tok = derive_llm_token(
        secret, user_id="template-default", role="default", source_type="template", shell_id="cccc3333dddd4444"
    )

    async with app.router.lifespan_context(app):
        async with _login_client(app, "admin") as admin_client:
            # Set role default: daily=150, monthly=250
            put_role = await admin_client.put(
                "/api/admin/quotas/role/default",
                headers=ORIGIN,
                json={"daily_limit_tokens": 150, "monthly_limit_tokens": 250},
            )
            assert put_role.status_code == 200

        async with _client_with_ip(app, "172.19.0.51") as alice_client:
            # Request #1: 100 tokens -> allowed (pending=100 < 150)
            r1 = await alice_client.post(
                "/internal/llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"model": "deepseek-v3", "stream": False, "messages": []},
            )
            assert r1.status_code == 200

            # Request #2: 100 more tokens (total 200 >= daily 150) -> allowed before exceeding, now daily_used=200
            r2 = await alice_client.post(
                "/internal/llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"model": "deepseek-v3", "stream": False, "messages": []},
            )
            assert r2.status_code == 200

            # Immediate Request #3 (even before background writer commits!) -> blocked by pending accounting!
            r3 = await alice_client.post(
                "/internal/llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"model": "deepseek-v3", "stream": False, "messages": []},
            )
            assert r3.status_code == 429
            err = r3.json()["error"]
            assert err["type"] == "insufficient_quota"
            assert err["code"] == "insufficient_quota"
            assert "今日" in err["message"]

        # Template container does NOT consume employee quota and bypasses user block
        async with _client_with_ip(app, "172.19.0.99") as tpl_client:
            rt = await tpl_client.post(
                "/internal/llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {tpl_tok}"},
                json={"model": "deepseek-v3", "stream": False, "messages": []},
            )
            assert rt.status_code == 200

        # Advance to next day: daily resets (0), monthly is 200 < 250 -> 1 more allowed, then monthly blocks!
        await store.flush()
        clock.advance(days=1)
        async with _client_with_ip(app, "172.19.0.51") as alice_client:
            r4 = await alice_client.post(
                "/internal/llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"model": "deepseek-v3", "stream": False, "messages": []},
            )
            assert r4.status_code == 200  # monthly_used now 300 >= 250

            r5 = await alice_client.post(
                "/internal/llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"model": "deepseek-v3", "stream": False, "messages": []},
            )
            assert r5.status_code == 429
            assert r5.json()["error"]["code"] == "insufficient_quota"
            assert "本月" in r5.json()["error"]["message"]

        # User override beats role default (user overrides monthly=500, inherits role daily=150)
        async with _login_client(app, "admin") as admin_client:
            put_user = await admin_client.put(
                "/api/admin/quotas/user/alice",
                headers=ORIGIN,
                json={"daily_limit_tokens": None, "monthly_limit_tokens": 500},
            )
            assert put_user.status_code == 200

        async with _client_with_ip(app, "172.19.0.51") as alice_client:
            r6 = await alice_client.post(
                "/internal/llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"model": "deepseek-v3", "stream": False, "messages": []},
            )
            assert r6.status_code == 200


# ---------------------------------------------------------------------------
# 6. Client disconnect cancellation & graceful shutdown flush
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_disconnect_cancels_upstream_and_leaves_unmetered_row(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    secret = resolve_gateway_secret(cfg)
    runtime = _FakeNetworkRuntime()
    runtime.identities["alice"] = ContainerNetworkIdentity(
        user_id="alice", ip_address="127.0.0.1", role="default", shell_id="1111222233334444", source_type="user"
    )

    upstream = _MockUpstreamTransport()
    upstream_closed = asyncio.Event()
    first_chunk_sent = asyncio.Event()

    async def _slow_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield b'data: {"id":"slow","model":"deepseek-v3","choices":[{"delta":{"content":"part1"}}]}\n\n'
            first_chunk_sent.set()
            await asyncio.sleep(30.0)
            yield b'data: {"id":"slow","usage":{"prompt_tokens":99,"completion_tokens":1,"total_tokens":100}}\n\n'

        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_StreamWithCloseHook(_gen(), upstream_closed),
        )

    upstream.handler = _slow_handler
    await database.migrate()
    store = LlmUsageStore(database)
    proxy_service = LlmProxyService(
        cfg, store, PresetManager(presets_dir), secret, httpx.AsyncClient(transport=upstream)
    )
    app = create_app(
        cfg,
        database=database,
        auth=_StubAuth(),
        runtime=runtime,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_proxy=proxy_service,
    )
    alice_tok = derive_llm_token(
        secret, user_id="alice", role="default", source_type="user", shell_id="1111222233334444"
    )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=5)
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with AsyncClient(base_url=origin, trust_env=False) as client:
                async with client.stream(
                    "POST",
                    "/internal/llm/v1/chat/completions",
                    headers={"Authorization": f"Bearer {alice_tok}"},
                    json={"model": "deepseek-v3", "stream": True, "messages": []},
                ) as resp:
                    assert resp.status_code == 200
                    it = resp.aiter_bytes()
                    chunk = await anext(it)
                    assert b"part1" in chunk
                    assert proxy_service.active_streams == 1
                    # Client disconnects immediately after first chunk

            async with asyncio.timeout(3):
                while proxy_service.active_streams > 0 or not upstream_closed.is_set():
                    await asyncio.sleep(0.01)
            assert proxy_service.active_streams == 0
        finally:
            server.should_exit = True
            async with asyncio.timeout(10):
                await serving

    # The cut stream carries no usage figure: booked as 0 tokens, but not silently skipped
    # The cut stream carries no usage figure: booked as 0 tokens, but not silently skipped
    async with database.session_factory() as session:
        rows = (await session.scalars(select(LlmUsageEvent))).all()
    assert [(r.status_code, r.total_tokens, r.user_id) for r in rows] == [
        (UNMETERED_CLIENT_STATUS, 0, "alice")
    ]


# ---------------------------------------------------------------------------
# 7. Admin Quota/Usage APIs & Self Quota API + Audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_and_self_llm_apis_filtering_sorting_and_audit(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    secret = resolve_gateway_secret(cfg)
    await database.migrate()
    store = LlmUsageStore(database)
    audit = AuditStore(database)

    t0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    await store.record_usage_now(
        UsageRecord("alice", "default", "user", "deepseek-v3", 100, 50, 20, 150, 300, 200, t0)
    )
    await store.record_usage_now(
        UsageRecord(
            "bob",
            "admin",
            "user",
            "qwen-coder",
            400,
            100,
            50,
            500,
            900,
            200,
            t0 + timedelta(hours=2),
        )
    )
    await store.record_usage_now(
        UsageRecord(
            "template-default",
            "default",
            "template",
            "deepseek-v3",
            80,
            20,
            0,
            100,
            150,
            200,
            t0 + timedelta(hours=4),
        )
    )

    app = create_app(
        cfg,
        database=database,
        auth=_StubAuth(),
        audit=audit,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_proxy=LlmProxyService(
            cfg, store, PresetManager(presets_dir), secret, httpx.AsyncClient()
        ),
    )

    async with app.router.lifespan_context(app):
        async with (
            _login_client(app, "alice") as alice_client,
            _login_client(app, "admin") as admin_client,
        ):
            # Non-admin denied on admin endpoints
            assert (await alice_client.get("/api/admin/quotas")).status_code == 403
            assert (await alice_client.get("/api/admin/llm/usage")).status_code == 403

            # Validation rejects bool / negative / unknown field / bad scope without echoing secrets
            bad_put = await admin_client.put(
                "/api/admin/quotas/user/alice",
                headers=ORIGIN,
                json={"daily_limit_tokens": True},
            )
            assert bad_put.status_code == 400
            bad_neg = await admin_client.put(
                "/api/admin/quotas/user/alice",
                headers=ORIGIN,
                json={"daily_limit_tokens": -5},
            )
            assert bad_neg.status_code == 400
            bad_scope = await admin_client.put(
                "/api/admin/quotas/org/eng",
                headers=ORIGIN,
                json={"daily_limit_tokens": 100},
            )
            assert bad_scope.status_code == 400

            # Upsert, list, self-quota, delete
            ok_put = await admin_client.put(
                "/api/admin/quotas/role/default",
                headers=ORIGIN,
                json={"daily_limit_tokens": 1000, "monthly_limit_tokens": 20000},
            )
            assert ok_put.status_code == 200
            listed = await admin_client.get("/api/admin/quotas")
            assert listed.status_code == 200 and len(listed.json()["quotas"]) == 1

            me_quota = await alice_client.get("/api/me/llm/quota")
            assert me_quota.status_code == 200
            assert me_quota.json()["daily_limit_tokens"] == 1000
            assert me_quota.json()["daily_source"] == "role"

            # Multi-dimensional usage query + sort + time filter
            all_usage = await admin_client.get("/api/admin/llm/usage?sort_by=total_tokens")
            assert all_usage.status_code == 200
            body = all_usage.json()
            assert body["summary"] == {
                "request_count": 3,
                "prompt_tokens": 580,
                "completion_tokens": 170,
                "cached_tokens": 70,
                "total_tokens": 750,
                "unmetered_count": 0,
            }
            assert [item["user_id"] for item in body["items"]] == ["bob", "alice", "template-default"]
            assert [b["model"] for b in body["by_model"]] == ["qwen-coder", "deepseek-v3"]

            tpl_only = await admin_client.get("/api/admin/llm/usage?source_type=template")
            assert tpl_only.status_code == 200
            assert tpl_only.json()["summary"]["total_tokens"] == 100

            windowed = await admin_client.get(
                "/api/admin/llm/usage?start=2026-12-08T13:00:00Z&end=2026-12-08T15:00:00Z",
            )
            assert windowed.status_code == 200
            assert [item["user_id"] for item in windowed.json()["items"]] == ["bob"]

            bad_ts = await admin_client.get("/api/admin/llm/usage?start=not-a-date")
            assert bad_ts.status_code == 400

            deleted = await admin_client.delete(
                "/api/admin/quotas/role/default",
                headers=ORIGIN,
            )
            assert deleted.status_code == 200 and deleted.json()["deleted"] is True

            audits = await audit.recent(limit=10)
            actions = [entry.action for entry in audits]
            assert "admin.quota_update" in actions
            assert "admin.quota_delete" in actions


# ---------------------------------------------------------------------------
# 8. Requests without a usage figure stay visible as 0-token "unmetered" rows
# ---------------------------------------------------------------------------


def _sse_response(agen: AsyncIterator[bytes]) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        stream=_StreamWithCloseHook(agen, asyncio.Event()),
    )


@pytest.mark.asyncio
async def test_unmetered_requests_stay_visible_in_the_ledger(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    secret = resolve_gateway_secret(cfg)
    runtime = _FakeNetworkRuntime()
    runtime.identities["alice"] = ContainerNetworkIdentity(
        user_id="alice", ip_address="172.19.0.51", role="default", shell_id="aaaa1111bbbb2222", source_type="user"
    )

    upstream = _MockUpstreamTransport()
    await database.migrate()
    store = LlmUsageStore(database)
    app = create_app(
        cfg,
        database=database,
        auth=_StubAuth(),
        runtime=runtime,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_proxy=LlmProxyService(
            cfg, store, PresetManager(presets_dir), secret, httpx.AsyncClient(transport=upstream)
        ),
    )
    alice_tok = derive_llm_token(
        secret, user_id="alice", role="default", source_type="user", shell_id="aaaa1111bbbb2222"
    )
    auth = {"Authorization": f"Bearer {alice_tok}"}
    completions = "/internal/llm/v1/chat/completions"
    stream_call = {"model": "deepseek-v3", "stream": True, "messages": []}

    async def _booked() -> list[tuple[int, int]]:
        """``(status_code, total_tokens)`` per ledger row, oldest first, once all writes landed."""
        await store.flush()
        async with database.session_factory() as session:
            rows = (await session.scalars(select(LlmUsageEvent).order_by(LlmUsageEvent.id.asc()))).all()
        return [(r.status_code, r.total_tokens) for r in rows]

    async def _drop_client(method: str, url: str, resumed: asyncio.Event) -> None:
        """Start a call, wait for the upstream generator to run past its chunk (by then the proxy
        has fed that chunk to its tap), then drop the client the way a bypass script would."""
        async with _client_with_ip(app, "172.19.0.51") as alice:
            task = asyncio.create_task(alice.request(method, url, headers=auth, json=stream_call))
            async with asyncio.timeout(5):
                await resumed.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    # A. Upstream breaks mid-stream -> 502 row; the client sees a cut stream
    async def _broken_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield b'data: {"id":"b","model":"deepseek-v3","choices":[{"delta":{"content":"part"}}]}\n\n'
            raise httpx.ReadError("upstream went away")

        return _sse_response(_gen())

    upstream.handler = _broken_handler
    async with _client_with_ip(app, "172.19.0.51") as alice:
        with pytest.raises(RuntimeError, match="upstream LLM stream interrupted"):
            await alice.post(completions, headers=auth, json=stream_call)
    assert await _booked() == [(UNMETERED_UPSTREAM_STATUS, 0)]

    # B. The bypass: read the whole answer, then vanish before the usage chunk -> 499 row
    answer_sent = asyncio.Event()

    async def _withheld_usage_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield (
                b'data: {"id":"c","model":"deepseek-v3","choices":[{"delta":{"content":"full answer"},'
                b'"finish_reason":"stop"}]}\n\n'
            )
            answer_sent.set()
            await asyncio.sleep(30)
            yield (
                b'data: {"id":"c","choices":[],"usage":{"prompt_tokens":120,"completion_tokens":30,'
                b'"total_tokens":150}}\n\n'
            )

        return _sse_response(_gen())

    upstream.handler = _withheld_usage_handler
    await _drop_client("POST", completions, answer_sent)
    assert (await _booked())[-1] == (UNMETERED_CLIENT_STATUS, 0)

    # C. Cut only after the usage chunk arrived -> the real figures are still booked
    usage_sent = asyncio.Event()

    async def _usage_then_hang_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield b'data: {"id":"u","model":"deepseek-v3","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            yield (
                b'data: {"id":"u","choices":[],"usage":{"prompt_tokens":120,"completion_tokens":30,'
                b'"total_tokens":150,"prompt_tokens_details":{"cached_tokens":40}}}\n\n'
            )
            usage_sent.set()
            await asyncio.sleep(30)
            yield b"data: [DONE]\n\n"

        return _sse_response(_gen())

    upstream.handler = _usage_then_hang_handler
    await _drop_client("POST", completions, usage_sent)
    assert (await _booked())[-1] == (200, 150)

    # D. Answered in full without any usage figure -> 502 row; include_usage opt-out is not forwarded
    async def _usage_less_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield b'data: {"id":"n","model":"deepseek-v3","choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
            yield b"data: [DONE]\n\n"

        return _sse_response(_gen())

    upstream.handler = _usage_less_handler
    async with _client_with_ip(app, "172.19.0.51") as alice:
        opted_out = {**stream_call, "stream_options": {"include_usage": False}}
        assert (await alice.post(completions, headers=auth, json=opted_out)).status_code == 200
    assert json.loads(upstream.requests[-1]["body"])["stream_options"]["include_usage"] is True
    assert (await _booked())[-1] == (UNMETERED_UPSTREAM_STATUS, 0)

    # E. A cut GET is no completion and leaves no row
    body_started = asyncio.Event()

    async def _slow_models_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield b'{"object":"list","data":[]}'
            body_started.set()
            await asyncio.sleep(30)

        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=_StreamWithCloseHook(_gen(), asyncio.Event()),
        )

    upstream.handler = _slow_models_handler
    before = await _booked()
    await _drop_client("GET", "/internal/llm/v1/models", body_started)
    assert await _booked() == before

    assert await _booked() == [
        (UNMETERED_UPSTREAM_STATUS, 0),
        (UNMETERED_CLIENT_STATUS, 0),
        (200, 150),
        (UNMETERED_UPSTREAM_STATUS, 0),
    ]
    async with _login_client(app, "admin") as admin:
        summary = (await admin.get("/api/admin/llm/usage?user_id=alice")).json()["summary"]
    assert summary["request_count"] == 4
    assert summary["total_tokens"] == 150
    assert summary["unmetered_count"] == 3


# ---------------------------------------------------------------------------
# 9. A stream cut at the drain deadline is booked and flushed before the process exits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_cut_at_drain_deadline_is_booked_before_exit(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uvicorn cancels the in-flight stream, then runs the lifespan at once. The row booked
    while that stream unwinds must still reach SQLite before the database is closed."""
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    secret = resolve_gateway_secret(cfg)
    runtime = _FakeNetworkRuntime()
    runtime.identities["alice"] = ContainerNetworkIdentity(
        user_id="alice", ip_address="127.0.0.1", role="default", shell_id="1111222233334444", source_type="user"
    )

    upstream = _MockUpstreamTransport()

    async def _slow_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield b'data: {"id":"slow","model":"deepseek-v3","choices":[{"delta":{"content":"part1"}}]}\n\n'
            await asyncio.sleep(30.0)
            yield b'data: {"id":"slow","usage":{"prompt_tokens":99,"completion_tokens":1,"total_tokens":100}}\n\n'

        return _sse_response(_gen())

    upstream.handler = _slow_handler
    await database.migrate()
    store = LlmUsageStore(database)
    proxy_service = LlmProxyService(
        cfg, store, PresetManager(presets_dir), secret, httpx.AsyncClient(transport=upstream)
    )
    app = create_app(
        cfg,
        database=database,
        auth=_StubAuth(),
        runtime=runtime,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_proxy=proxy_service,
    )
    alice_tok = derive_llm_token(
        secret, user_id="alice", role="default", source_type="user", shell_id="1111222233334444"
    )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1)
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with AsyncClient(base_url=origin, trust_env=False) as client:
                async with client.stream(
                    "POST",
                    "/internal/llm/v1/chat/completions",
                    headers={"Authorization": f"Bearer {alice_tok}"},
                    json={"model": "deepseek-v3", "stream": True, "messages": []},
                ) as resp:
                    assert resp.status_code == 200
                    # Keep the iterator alive: dropped, it closes the connection, which
                    # would turn this into a client disconnect instead of a drain deadline.
                    chunks = resp.aiter_bytes()
                    assert b"part1" in await anext(chunks)
                    assert proxy_service.active_streams == 1

                    # SIGTERM with the client still waiting: the drain window elapses
                    started = time.monotonic()
                    server.should_exit = True
                    async with asyncio.timeout(10):
                        await serving
                    assert 0.9 <= time.monotonic() - started < 8
        finally:
            server.should_exit = True
            async with asyncio.timeout(10):
                await serving

    async with database.session_factory() as session:
        rows = (await session.scalars(select(LlmUsageEvent))).all()
    assert [(r.status_code, r.total_tokens) for r in rows] == [(UNMETERED_CLIENT_STATUS, 0)]


# ---------------------------------------------------------------------------
# 10. aclose() lets a stream cut right at the drain deadline land before the flush
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_aclose_lets_a_stream_cut_at_the_deadline_land_before_the_flush(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lifespan starts while the stream uvicorn just cancelled is still unwinding, so
    its row is booked a few loop iterations into ``aclose()``: the flush must wait for it."""
    monkeypatch.setenv(KEY_ENV, REAL_KEY)
    presets_dir = _write_presets(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    secret = resolve_gateway_secret(cfg)
    runtime = _FakeNetworkRuntime()
    runtime.identities["alice"] = ContainerNetworkIdentity(
        user_id="alice", ip_address="172.19.0.51", role="default", shell_id="aaaa1111bbbb2222", source_type="user"
    )

    upstream = _MockUpstreamTransport()
    answer_sent = asyncio.Event()

    async def _slow_handler(_req: httpx.Request, _body: bytes) -> httpx.Response:
        async def _gen() -> AsyncIterator[bytes]:
            yield b'data: {"id":"s","model":"deepseek-v3","choices":[{"delta":{"content":"part"}}]}\n\n'
            answer_sent.set()
            await asyncio.sleep(30.0)

        return _sse_response(_gen())

    upstream.handler = _slow_handler
    await database.migrate()
    store = LlmUsageStore(database)
    proxy_service = LlmProxyService(
        cfg, store, PresetManager(presets_dir), secret, httpx.AsyncClient(transport=upstream)
    )
    app = create_app(
        cfg,
        database=database,
        auth=_StubAuth(),
        runtime=runtime,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        llm_proxy=proxy_service,
    )
    alice_tok = derive_llm_token(
        secret, user_id="alice", role="default", source_type="user", shell_id="aaaa1111bbbb2222"
    )

    order: list[str] = []
    real_enqueue, real_flush = store.enqueue_usage, store.flush

    def _spy_enqueue(record: UsageRecord) -> None:
        order.append("enqueue")
        real_enqueue(record)

    async def _spy_flush(timeout: float = 3.0) -> int:
        order.append("flush")
        return await real_flush(timeout=timeout)

    monkeypatch.setattr(store, "enqueue_usage", _spy_enqueue)
    monkeypatch.setattr(store, "flush", _spy_flush)

    async with _client_with_ip(app, "172.19.0.51") as alice:
        in_flight = asyncio.create_task(
            alice.post(
                "/internal/llm/v1/chat/completions",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"model": "deepseek-v3", "stream": True, "messages": []},
            )
        )
        async with asyncio.timeout(5):
            await answer_sent.wait()
        assert proxy_service.active_streams == 1

        # The lifespan begins, then the drain deadline cuts the stream while it unwinds
        closing = asyncio.create_task(proxy_service.aclose())
        await asyncio.sleep(0)
        in_flight.cancel()
        with pytest.raises(asyncio.CancelledError):
            await in_flight
        await closing

    assert order == ["enqueue", "flush"]
    async with database.session_factory() as session:
        rows = (await session.scalars(select(LlmUsageEvent))).all()
    assert [(r.status_code, r.total_tokens) for r in rows] == [(UNMETERED_CLIENT_STATUS, 0)]
