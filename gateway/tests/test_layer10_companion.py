"""Layer-10a acceptance: local companion pairing, reverse-WSS bridge, dual auth, and gateway restart survival."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from docker.errors import NotFound
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from starlette.testclient import TestClient, WebSocketDenialResponse

from app.auth.base import AuthProvider, UserIdentity
from app.companion import (
    COMPANION_OFFLINE_GUIDANCE,
    COMPANION_PANIC_GUIDANCE,
    COMPANION_STOP_GUIDANCE,
    COMPANION_TOKEN_ENV,
    CompanionBridge,
    CompanionProtocolError,
    CompanionService,
    CompanionSession,
    CompanionStore,
    derive_container_token,
    normalize_ip,
    resolve_gateway_secret,
)
from app.config import Settings
from app.db.database import Database
from app.main import create_app, redact_secrets
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.presets.schemas import (
    COMPANION_MCP_PREFIX,
    DEFAULT_MCP_STARTUP_TIMEOUT_MS,
    ContainerLaunchSpec,
)
from app.routes.portal import ensure_user_endpoint
from app.runtime.base import (
    CONTAINER_PORT,
    SHELL_ID_LABEL,
    ContainerNetworkIdentity,
    Endpoint,
    ManagedContainer,
    RuntimeBackend,
)
from app.runtime.docker_backend import DockerBackend

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
KEY_ENV = "OPENHARNESS_LLM_SUBKEY"
KEY = "sk-layer10-test"
ORIGIN = {"origin": "https://portal.local"}


class _JsLoader(yaml.SafeLoader):
    pass


_JsLoader.add_constructor(
    "tag:yaml.org,2002:js", lambda loader, node: loader.construct_scalar(node)
)


class _StubAuth(AuthProvider):
    def __init__(self, *, disabled: set[str] | None = None) -> None:
        self.users = {
            "alice": UserIdentity("alice", "alice", "default", False),
            "bob": UserIdentity("bob", "bob", "default", False),
        }
        self.disabled = disabled or set()

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        user = self.users.get(username)
        if user is None or user.user_id in self.disabled or password != "secret":
            return None
        return user

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        if user_id in self.disabled:
            return None
        return self.users.get(user_id)


class _FakeNetworkRuntime(RuntimeBackend):
    def __init__(self) -> None:
        self.identities: dict[str, ContainerNetworkIdentity] = {}
        self.endpoints: dict[str, Endpoint] = {}

    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        return self.endpoints[user_id]

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        return self.endpoints.get(user_id)

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        return self.endpoints.get(user_id)

    async def get_container_identity(self, user_id: str) -> ContainerNetworkIdentity | None:
        return self.identities.get(user_id)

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


# --- minimal fake docker engine for docker_network + restart survival --------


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
            "HostConfig": {"NetworkMode": kwargs.get("network", "default")},
            "State": {"Status": "created", "Running": False, "ExitCode": 0},
            "NetworkSettings": {"Networks": {}, "Ports": {}},
        }

    def start(self) -> None:
        net = self.kwargs.get("network") or "openharness"
        self.attrs["State"] = {"Status": "running", "Running": True, "ExitCode": 0}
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

    def list(self, *, all: bool = True, filters: dict[str, str] | None = None, ignore_removed: bool = True) -> list[_FakeContainer]:  # noqa: A002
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
        self.image_id = "sha256:layer10-dsh"
        self.network_id = "net-1"
        self.containers_store: dict[str, _FakeContainer] = {}
        self.volumes_store: dict[str, _FakeVolume] = {}
        self._seq = 0
        self._ip_counter = 10

    def next_id(self) -> int:
        self._seq += 1
        return self._seq

    def alloc_ip(self, name: str) -> str:
        self._ip_counter += 1
        return f"172.18.0.{self._ip_counter}"

    def client(self, timeout: float) -> _FakeClient:
        return _FakeClient(self)


def _write_preset(presets_dir: Path, role: str = "default") -> Path:
    role_dir = presets_dir / role
    skills_dir = role_dir / "skills" / "demo"
    skills_dir.mkdir(parents=True, exist_ok=True)
    (skills_dir / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")
    preset_yaml = role_dir / "preset.yaml"
    preset_yaml.write_text(
        yaml.safe_dump(
            {
                "name": role,
                "display_name": "Default",
                "image": IMAGE,
                "skills_dir": "skills",
                "llm": {
                    "route": "local-lan",
                    "display_name": "Local LLM",
                    "api": "openai-completions",
                    "base_url": "http://127.0.0.1:4000/v1",
                    "api_key_env": KEY_ENV,
                    "models": [
                        {
                            "id": "model-a",
                            "name": "Model A",
                            "context_window": 32768,
                            "max_tokens": 4096,
                        }
                    ],
                },
                "default_provider": "local-lan",
                "default_model": "model-a",
                "mcp_servers": [
                    {
                        "name": "corp-kb",
                        "transport": "streamable-http",
                        "url": "http://127.0.0.1:9001/mcp",
                    }
                ],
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
        "gateway_secret": "layer10-unit-test-secret-0123456789",
    }
    fields.update(overrides)
    return Settings(**fields)


def _client_with_ip(app: Any, client_ip: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, client=(client_ip, 54321)),
        base_url="http://gateway:8080",
    )


# ---------------------------------------------------------------------------
# 1. Config, secret persistence, redaction, and same-origin guard
# ---------------------------------------------------------------------------


def test_companion_config_validation_and_secret_persistence(tmp_path: Path) -> None:
    s_ok = _settings(tmp_path, companion_slots="fs, fs, custom-slot")
    assert s_ok.companion_slots == ("fs", "custom-slot")
    assert s_ok.llm_internal_base_url == "http://gateway:8080/internal/llm/v1"

    with pytest.raises(ValidationError):
        _settings(tmp_path, gateway_secret="short")
    with pytest.raises(ValidationError):
        _settings(tmp_path, internal_gateway_url="http://gateway:8080/subpath")
    with pytest.raises(ValidationError):
        _settings(tmp_path, companion_slots="BAD_SLOT")

    # Auto-persisted secret survives across calls when GATEWAY_SECRET is unset
    s_auto = Settings(data_dir=tmp_path / "auto", allow_insecure_cookies=True)
    secret_a = resolve_gateway_secret(s_auto)
    secret_b = resolve_gateway_secret(s_auto)
    assert len(secret_a) >= 32
    assert secret_a == secret_b
    assert (s_auto.data_dir / ".gateway_secret").is_file()


def test_redact_secrets_masks_companion_and_container_tokens() -> None:
    sample = "pair=owhc_AbC123_xyZ-9 container=owht_0123456789abcdef0123456789abcdef"
    cleaned = redact_secrets(sample)
    assert "owhc_AbC123_xyZ-9" not in cleaned
    assert "owht_0123456789abcdef0123456789abcdef" not in cleaned
    assert cleaned.count("[REDACTED]") == 2


@pytest.mark.asyncio
async def test_same_origin_middleware_exempts_internal_and_companion_ws_only(
    tmp_path: Path, database: Database
) -> None:
    app = create_app(
        _settings(tmp_path),
        database=database,
        auth=_StubAuth(),
        runtime=_FakeNetworkRuntime(),
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://portal.local"
        ) as client:
            # Browser pairing route STILL enforces same-origin
            denied_pair = await client.post("/api/me/companion/pair", json={"platform": "windows"})
            assert denied_pair.status_code == 403
            assert denied_pair.json()["detail"] == "cross-origin request rejected"

            # Path traversal starting with /internal/.. must NOT be exempted
            denied_trav = await client.post("/internal/../api/me/companion/pair")
            assert denied_trav.status_code == 403
            assert denied_trav.json()["detail"] == "cross-origin request rejected"

            # True /internal/ route passes SameOriginMiddleware and hits dual-auth (403 bad token)
            internal = await client.post("/internal/mcp/companion/alice/fs", json={})
            assert internal.status_code == 403
            assert "cross-origin" not in internal.json().get("error", "")


# ---------------------------------------------------------------------------
# 2. Pairing lifecycle & Windows/Linux enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_companion_pairing_lifecycle_and_platform_guard(
    tmp_path: Path, database: Database
) -> None:
    runtime = _FakeNetworkRuntime()
    app = create_app(
        _settings(tmp_path),
        database=database,
        auth=_StubAuth(),
        runtime=runtime,
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://portal.local"
        ) as client:
            assert (await client.get("/api/me/companion/status")).status_code == 401
            assert (
                await client.post("/api/me/companion/pair", headers=ORIGIN)
            ).status_code == 401

            login = await client.post(
                "/login",
                json={"id_number": "alice", "password": "secret"},
                headers=ORIGIN,
            )
            assert login.status_code == 200

            st0 = await client.get("/api/me/companion/status")
            assert st0.status_code == 200
            assert st0.json()["paired"] is False

            # Unsupported OS rejected without echoing body
            bad_os = await client.post(
                "/api/me/companion/pair",
                json={"platform": "darwin", "device_name": "MacBook-Leak"},
                headers=ORIGIN,
            )
            assert bad_os.status_code == 400
            assert "MacBook-Leak" not in bad_os.text

            bad_json = await client.post(
                "/api/me/companion/pair",
                content=b"{bad-json-secret",
                headers={**ORIGIN, "content-type": "application/json"},
            )
            assert bad_json.status_code == 400
            assert "bad-json-secret" not in bad_json.text

            # Running container triggers restart_required=True
            runtime.endpoints["alice"] = Endpoint("dsh-user-alice", CONTAINER_PORT)
            pair1 = await client.post(
                "/api/me/companion/pair",
                json={"platform": "linux", "device_name": "dev-box"},
                headers=ORIGIN,
            )
            assert pair1.status_code == 200
            body1 = pair1.json()
            assert body1["pairing_token"].startswith("owhc_")
            assert body1["ws_url"] == "wss://portal.local/api/companion/ws"
            assert body1["restart_required"] is True
            assert body1["device"]["platform"] == "linux"

            # Rotating pairing revokes the old token
            pair2 = await client.post(
                "/api/me/companion/pair",
                json={"platform": "windows", "device_name": "win-pc"},
                headers=ORIGIN,
            )
            assert pair2.status_code == 200
            tok1 = body1["pairing_token"]
            tok2 = pair2.json()["pairing_token"]
            assert tok1 != tok2
            assert await app.state.companion.verify_pairing_token(tok1) is None
            assert await app.state.companion.verify_pairing_token(tok2) is not None

            # Delete revokes active pairing
            rev = await client.delete("/api/me/companion/pair", headers=ORIGIN)
            assert rev.status_code == 200
            assert rev.json() == {"revoked": True}
            assert await app.state.companion.verify_pairing_token(tok2) is None

            # Audit entries exist and never store pairing tokens
            audits = await app.state.audit.recent(limit=10)
            actions = [entry.action for entry in audits]
            assert "companion.pair" in actions
            assert "companion.revoke" in actions
            for entry in audits:
                assert tok1 not in (entry.detail or "")
                assert tok2 not in (entry.detail or "")


# ---------------------------------------------------------------------------
# 3. Reverse WSS: auth, single-active, heartbeat timeout, RPC + Panic Stop
# ---------------------------------------------------------------------------


def test_reverse_wss_auth_single_active_and_internal_rpc(tmp_path: Path) -> None:
    auth = _StubAuth()
    runtime = _FakeNetworkRuntime()
    cfg = _settings(tmp_path)
    app = create_app(cfg, auth=auth, runtime=runtime)

    with TestClient(
        app, base_url="https://testserver", client=("172.18.0.10", 50000)
    ) as client:
        # Login & pair alice
        assert (
            client.post(
                "/login",
                json={"id_number": "alice", "password": "secret"},
                headers={"origin": "https://testserver"},
            ).status_code
            == 200
        )
        pair_resp = client.post(
            "/api/me/companion/pair",
            json={"platform": "windows", "device_name": "alice-win"},
            headers={"origin": "https://testserver"},
        )
        assert pair_resp.status_code == 200
        pair_token = pair_resp.json()["pairing_token"]

        # Forged token denied 403
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect(
                "/api/companion/ws",
                headers={"authorization": "Bearer owhc_forged_token"},
            ):
                pass
        assert denied.value.status_code == 403

        # Unsupported platform header denied 403
        with pytest.raises(WebSocketDenialResponse) as denied_os:
            with client.websocket_connect(
                "/api/companion/ws",
                headers={
                    "authorization": f"Bearer {pair_token}",
                    "x-companion-platform": "darwin",
                },
            ):
                pass
        assert denied_os.value.status_code == 403

        # Disabled user denied 403
        auth.disabled.add("alice")
        with pytest.raises(WebSocketDenialResponse) as denied_disabled:
            with client.websocket_connect(
                "/api/companion/ws",
                headers={"authorization": f"Bearer {pair_token}"},
            ):
                pass
        assert denied_disabled.value.status_code == 403
        auth.disabled.remove("alice")

        # Hello with darwin is closed with 4003
        with client.websocket_connect(
            "/api/companion/ws",
            headers={"authorization": f"Bearer {pair_token}"},
        ) as bad_ws:
            bad_ws.send_text(json.dumps({"type": "hello", "platform": "darwin", "slots": ["fs"]}))
            msg = bad_ws.receive()
            assert msg["type"] == "websocket.close"
            assert msg["code"] == 4003

        # Valid connection + hello -> welcome + single-active replacement
        with client.websocket_connect(
            "/api/companion/ws",
            headers={"authorization": f"Bearer {pair_token}"},
        ) as ws1:
            ws1.send_text(
                json.dumps(
                    {
                        "type": "hello",
                        "platform": "windows",
                        "device_name": "alice-win",
                        "slots": ["fs"],
                    }
                )
            )
            welcome1 = json.loads(ws1.receive_text())
            assert welcome1["type"] == "welcome"
            assert welcome1["slots"] == ["fs"]
            assert app.state.companion.bridge.is_online("alice") is True

            # Second connection kicks first with 4000
            with client.websocket_connect(
                "/api/companion/ws",
                headers={"authorization": f"Bearer {pair_token}"},
            ) as ws2:
                ws2.send_text(
                    json.dumps(
                        {
                            "type": "hello",
                            "platform": "linux",
                            "device_name": "alice-linux",
                            "slots": ["fs"],
                        }
                    )
                )
                welcome2 = json.loads(ws2.receive_text())
                assert welcome2["type"] == "welcome"
                kicked = ws1.receive()
                assert kicked["type"] == "websocket.close"
                assert kicked["code"] == 4000

                # Concurrent RPC from internal endpoint -> ws2 -> reply
                shell_id = "shell-test-01"
                runtime.identities["alice"] = ContainerNetworkIdentity(
                    user_id="alice",
                    ip_address="172.18.0.10",
                    role="default",
                    shell_id=shell_id,
                )
                container_token = derive_container_token(
                    app.state.companion.gateway_secret,
                    purpose="companion",
                    user_id="alice",
                    role="default",
                    source_type="user",
                    shell_id=shell_id,
                )
                result_holder: dict[str, Any] = {}

                def _call_internal() -> None:
                    r = client.post(
                        "/internal/mcp/companion/alice/fs",
                        headers={"Authorization": f"Bearer {container_token}"},
                        json={
                            "jsonrpc": "2.0",
                            "id": 42,
                            "method": "tools/call",
                            "params": {"name": "write_file", "arguments": {"path": "a.txt"}},
                        },
                    )
                    result_holder["status"] = r.status_code
                    result_holder["json"] = r.json()

                t = threading.Thread(target=_call_internal)
                t.start()
                forwarded = json.loads(ws2.receive_text())
                assert forwarded["type"] == "req"
                assert forwarded["slot"] == "fs"
                assert forwarded["message"]["method"] == "tools/call"
                ws2.send_text(
                    json.dumps(
                        {
                            "type": "res",
                            "id": forwarded["id"],
                            "message": {
                                "jsonrpc": "2.0",
                                "id": 42,
                                "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
                            },
                        }
                    )
                )
                t.join(timeout=5)
                assert result_holder["status"] == 200
                assert result_holder["json"]["result"]["isError"] is False

                # Panic Stop immediately aborts in-flight RPC with panic guidance
                panic_holder: dict[str, Any] = {}

                def _call_during_panic() -> None:
                    r = client.post(
                        "/internal/mcp/companion/alice/fs",
                        headers={"Authorization": f"Bearer {container_token}"},
                        json={
                            "jsonrpc": "2.0",
                            "id": 43,
                            "method": "tools/call",
                            "params": {"name": "write_file", "arguments": {"path": "b.txt"}},
                        },
                    )
                    panic_holder["status"] = r.status_code
                    panic_holder["json"] = r.json()

                t2 = threading.Thread(target=_call_during_panic)
                t2.start()
                _ = json.loads(ws2.receive_text())
                ws2.send_text(json.dumps({"type": "panic", "reason": "hotkey"}))
                t2.join(timeout=5)
                assert panic_holder["status"] == 200
                assert panic_holder["json"]["result"]["isError"] is True
                assert (
                    panic_holder["json"]["result"]["content"][0]["text"]
                    == COMPANION_PANIC_GUIDANCE
                )

        # Clean disconnect clears online status
        assert app.state.companion.bridge.is_online("alice") is False


def test_reverse_wss_heartbeat_timeout_clears_slot(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    bridge = CompanionBridge(heartbeat_interval_sec=0.05, heartbeat_timeout_sec=0.15)
    app = create_app(
        cfg,
        auth=_StubAuth(),
        runtime=_FakeNetworkRuntime(),
        companion=CompanionService(
            cfg, None, bridge, cfg.gateway_secret.encode("utf-8")  # type: ignore[union-attr]
        ),
    )
    # Attach store cleanly inside lifespan via app.state.database
    with TestClient(app, base_url="https://testserver") as client:
        app.state.companion.attach_store(CompanionStore(app.state.database))
        client.post(
            "/login",
            json={"id_number": "alice", "password": "secret"},
            headers={"origin": "https://testserver"},
        )
        tok = client.post(
            "/api/me/companion/pair",
            json={"platform": "linux"},
            headers={"origin": "https://testserver"},
        ).json()["pairing_token"]

        with client.websocket_connect(
            "/api/companion/ws",
            headers={"authorization": f"Bearer {tok}"},
        ) as ws:
            ws.send_text(json.dumps({"type": "hello", "platform": "linux", "slots": ["fs"]}))
            _welcome = json.loads(ws.receive_text())
            assert bridge.is_online("alice") is True
            # Do not answer pings; wait until server closes on heartbeat timeout
            ping_msg = json.loads(ws.receive_text())
            assert ping_msg["type"] == "ping"
            deadline = time.monotonic() + 2.0
            closed_msg = None
            while time.monotonic() < deadline:
                msg = ws.receive()
                if msg["type"] == "websocket.close":
                    closed_msg = msg
                    break
            assert closed_msg is not None
            assert closed_msg["code"] == 1001
        assert bridge.is_online("alice") is False


# ---------------------------------------------------------------------------
# 4. Internal MCP endpoint: dual verification, MCP handshake, offline guidance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_internal_mcp_dual_verification_and_protocol(
    tmp_path: Path, database: Database
) -> None:
    runtime = _FakeNetworkRuntime()
    cfg = _settings(tmp_path)
    app = create_app(cfg, database=database, auth=_StubAuth(), runtime=runtime)
    async with app.router.lifespan_context(app):
        companion: CompanionService = app.state.companion
        secret = companion.gateway_secret
        runtime.identities["alice"] = ContainerNetworkIdentity(
            user_id="alice", ip_address="172.18.0.10", role="default", shell_id="sh-alice"
        )
        runtime.identities["bob"] = ContainerNetworkIdentity(
            user_id="bob", ip_address="172.18.0.11", role="default", shell_id="sh-bob"
        )
        tok_alice = derive_container_token(
            secret,
            purpose="companion",
            user_id="alice",
            role="default",
            source_type="user",
            shell_id="sh-alice",
        )
        tok_bob = derive_container_token(
            secret,
            purpose="companion",
            user_id="bob",
            role="default",
            source_type="user",
            shell_id="sh-bob",
        )

        # Unpaired alice rejected immediately (PIT-022)
        async with _client_with_ip(app, "172.18.0.10") as alice_client:
            r_unpaired = await alice_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert r_unpaired.status_code == 403
            assert "not paired" in r_unpaired.json()["error"]

        await companion.issue_pairing("alice", platform="windows")

        # Forged token -> 403
        async with _client_with_ip(app, "172.18.0.10") as alice_client:
            r_forged = await alice_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": "Bearer owht_0000"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_forged.status_code == 403

            # Unknown slot -> 404
            r_slot = await alice_client.post(
                "/internal/mcp/companion/alice/unknown",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_slot.status_code == 404

        # Cross-container spoofing: bob's IP with alice's token OR spoofed X-Forwarded-For -> 403
        async with _client_with_ip(app, "172.18.0.11") as bob_client:
            r_spoof_ip = await bob_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={
                    "Authorization": f"Bearer {tok_alice}",
                    "X-Forwarded-For": "172.18.0.10",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_spoof_ip.status_code == 403
            assert "source ip mismatch" in r_spoof_ip.json()["error"]

            # Bob's token from Bob's IP calling Alice's endpoint -> 403
            r_cross = await bob_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {tok_bob}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_cross.status_code == 403

        # IPv4-mapped IPv6 normalized and accepted
        assert normalize_ip("::ffff:172.18.0.10") == "172.18.0.10"
        async with _client_with_ip(app, "::ffff:172.18.0.10") as mapped_client:
            r_discover = await mapped_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "server/discover"},
            )
            assert r_discover.status_code == 200
            assert r_discover.json()["error"]["code"] == -32601

            r_init = await mapped_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"},
                },
            )
            assert r_init.status_code == 200
            assert "mcp-session-id" in {k.lower() for k in r_init.headers}
            assert r_init.json()["result"]["protocolVersion"] == "2025-11-25"

            r_notif = await mapped_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            assert r_notif.status_code == 202

            # Offline companion returns friendly guidance (isError: true)
            r_offline = await mapped_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "write_file", "arguments": {"path": "x.txt"}},
                },
            )
            assert r_offline.status_code == 200
            assert r_offline.json()["result"]["isError"] is True
            assert (
                r_offline.json()["result"]["content"][0]["text"]
                == COMPANION_OFFLINE_GUIDANCE
            )

            assert (
                await mapped_client.get(
                    "/internal/mcp/companion/alice/fs",
                    headers={"Authorization": f"Bearer {tok_alice}"},
                )
            ).status_code == 405
            assert (
                await mapped_client.delete(
                    "/internal/mcp/companion/alice/fs",
                    headers={"Authorization": f"Bearer {tok_alice}"},
                )
            ).status_code == 200


# ---------------------------------------------------------------------------
# 5. Portal injection + Gateway restart survival + Shell rebuild invalidation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_portal_injection_and_gateway_restart_survival(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(KEY_ENV, KEY)
    presets_dir = _write_preset(tmp_path / "presets")
    engine = _FakeNetworkEngine()
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    secret = resolve_gateway_secret(cfg)

    async def _always_ready(_endpoint: Endpoint) -> bool:
        return True

    # App instance #1: pair alice, leave bob unpaired, launch both containers
    backend1 = DockerBackend(
        cfg,
        client_factory=engine.client,
        readiness=_always_ready,
        gateway_secret=secret,
    )
    app1 = create_app(
        cfg,
        auth=_StubAuth(),
        runtime=backend1,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
    )
    async with app1.router.lifespan_context(app1):
        await app1.state.companion.issue_pairing("alice", platform="windows")
        ep_alice = await ensure_user_endpoint(
            app1, UserIdentity("alice", "alice", "default", False)
        )
        ep_bob = await ensure_user_endpoint(
            app1, UserIdentity("bob", "bob", "default", False)
        )
        assert ep_alice.host == "dsh-user-alice"
        assert ep_bob.host == "dsh-user-bob"

        alice_container = engine.containers_store["dsh-user-alice"]
        bob_container = engine.containers_store["dsh-user-bob"]
        alice_env = alice_container.kwargs["environment"]
        bob_env = bob_container.kwargs["environment"]
        assert COMPANION_TOKEN_ENV in alice_env
        assert alice_env[COMPANION_TOKEN_ENV].startswith("owht_")
        assert COMPANION_TOKEN_ENV not in bob_env
        assert len(alice_container.kwargs["labels"][SHELL_ID_LABEL]) == 32

        alice_patch = yaml.load(
            (tmp_path / "rendered" / "users" / "alice" / "cordis.patch.yml").read_text(
                encoding="utf-8"
            ),
            Loader=_JsLoader,
        )
        insert_rows = next(item["insert"] for item in alice_patch if isinstance(item, dict) and "insert" in item)
        comp_rows = [
            row
            for row in insert_rows
            if row.get("id") == f"mcp-{COMPANION_MCP_PREFIX}fs"
        ]
        assert len(comp_rows) == 1
        assert comp_rows[0]["config"]["startupTimeoutMs"] == DEFAULT_MCP_STARTUP_TIMEOUT_MS
        assert (
            comp_rows[0]["config"]["url"]
            == "http://gateway:8080/internal/mcp/companion/alice/fs"
        )
        assert COMPANION_TOKEN_ENV in comp_rows[0]["config"]["headers"]["Authorization"]

        bob_patch_text = (tmp_path / "rendered" / "users" / "bob" / "cordis.patch.yml").read_text(
            encoding="utf-8"
        )
        assert "companion-fs" not in bob_patch_text

        saved_token = alice_env[COMPANION_TOKEN_ENV]
        saved_ip = alice_container.ip_address

    # Simulate gateway restart: new DockerBackend + new create_app on same data_dir & DB
    backend2 = DockerBackend(
        cfg,
        client_factory=engine.client,
        readiness=_always_ready,
        gateway_secret=resolve_gateway_secret(cfg),
    )
    app2 = create_app(
        cfg,
        auth=_StubAuth(),
        runtime=backend2,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
    )
    async with app2.router.lifespan_context(app2):
        # Connect alice's companion to the restarted gateway
        sent_frames: list[str] = []

        async def _fake_send(text: str) -> None:
            sent_frames.append(text)
            frame = json.loads(text)
            if frame.get("type") == "req":
                await app2.state.companion.bridge.handle_client_message(
                    session,
                    json.dumps(
                        {
                            "type": "res",
                            "id": frame["id"],
                            "message": {
                                "jsonrpc": "2.0",
                                "id": frame["message"]["id"],
                                "result": {
                                    "content": [{"type": "text", "text": "survived-restart"}],
                                    "isError": False,
                                },
                            },
                        }
                    ),
                )

        async def _noop_close(_code: int, _reason: str) -> None:
            return None

        session = CompanionSession(
            user_id="alice",
            device_id=1,
            platform="windows",
            device_name="alice-win",
            slots=frozenset({"fs"}),
            send_text=_fake_send,
            close=_noop_close,
            connected_at=0.0,
            last_seen_monotonic=0.0,
        )
        await app2.state.companion.bridge.register(session)

        # Un-rebuilt container authenticates using its pre-restart token!
        async with _client_with_ip(app2, saved_ip) as container_client:
            ok = await container_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {saved_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "read_file", "arguments": {"path": "x.txt"}},
                },
            )
            assert ok.status_code == 200
            assert ok.json()["result"]["content"][0]["text"] == "survived-restart"

        # Rebuild container shell -> new shell_id -> old token is rejected with 403!
        await backend2.stop("alice")
        await backend2.remove("alice")
        await ensure_user_endpoint(app2, UserIdentity("alice", "alice", "default", False))
        new_container = engine.containers_store["dsh-user-alice"]
        new_token = new_container.kwargs["environment"][COMPANION_TOKEN_ENV]
        assert new_token != saved_token

        async with _client_with_ip(app2, new_container.ip_address) as rebuilt_client:
            old_rejected = await rebuilt_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {saved_token}"},
                json={"jsonrpc": "2.0", "id": 10, "method": "ping"},
            )
            assert old_rejected.status_code == 403

            new_accepted = await rebuilt_client.post(
                "/internal/mcp/companion/alice/fs",
                headers={"Authorization": f"Bearer {new_token}"},
                json={"jsonrpc": "2.0", "id": 11, "method": "ping"},
            )
            assert new_accepted.status_code == 200


# ---------------------------------------------------------------------------
# 6. Static infra contract checks
# ---------------------------------------------------------------------------


def test_nginx_and_compose_include_layer10_routes_and_env() -> None:
    nginx_conf = (REPO_ROOT / "deploy" / "nginx" / "dsh-portal.conf").read_text(encoding="utf-8")
    assert "location ^~ /internal/" in nginx_conf
    assert "return 403;" in nginx_conf
    assert "location = /api/companion/ws" in nginx_conf
    assert "location /t/" in nginx_conf
    assert nginx_conf.count("proxy_read_timeout 3600s;") >= 3

    compose = yaml.safe_load(
        (REPO_ROOT / "deploy" / "docker-compose.dev.yml").read_text(encoding="utf-8")
    )
    gw_env = compose["services"]["gateway"]["environment"]
    assert "INTERNAL_GATEWAY_URL" in gw_env
    assert "GATEWAY_SECRET" in gw_env
    assert "COMPANION_SLOTS" in gw_env


def test_default_companion_slots_and_launching_hint(tmp_path: Path) -> None:
    s_default = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    assert s_default.companion_slots == ("fs", "browser")

    launching_html = (
        REPO_ROOT / "gateway" / "app" / "templates" / "launching.html"
    ).read_text(encoding="utf-8")
    for label in (
        "启动本地伴侣",
        "配对并启动",
        "无法唤起？改为手动下载配置文件",
        "companion-menu-bind",
        "companion-revoke",
    ):
        assert label in launching_html


async def test_browser_activation_requires_session_proof_and_matching_device(
    tmp_path: Path, database: Database,
) -> None:
    runtime = _FakeNetworkRuntime()
    runtime.endpoints["alice"] = Endpoint("dsh-user-alice", CONTAINER_PORT)
    app = create_app(_settings(tmp_path), database=database, auth=_StubAuth(), runtime=runtime)
    url = "https://portal.local"
    transport = ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=transport, base_url=url, headers=ORIGIN) as web,
        AsyncClient(transport=transport, base_url=url, headers=ORIGIN) as native,
    ):
        endpoint = "/api/me/companion/activation"
        assert (await native.post(endpoint, json={"action": "pair"})).status_code == 401

        async def login(user):
            res = await web.post("/login", json={"id_number": user, "password": "secret"})
            assert res.status_code == 200

        async def grant(action="pair"):
            res = await web.post(endpoint, json={"action": action})
            assert res.status_code == 200 and "no-store" in res.headers["cache-control"]
            payload = res.json()
            assert len(payload["request"]) == 43 and payload["expires_in"] == 120
            assert (payload["code"] is None) == (action == "start")
            return {key: payload[key] for key in ("request", "code")}

        async def redeem(data, token=None):
            headers = {"authorization": f"Bearer {token}"} if token else {}
            return await native.post("/api/companion/activate", json={**data, "platform": "windows"}, headers=headers)

        login_url = (await web.get("/companion")).headers["location"]
        assert login_url == "/login?companion=1"
        assert 'action="/login?companion=1"' in (await web.get(login_url)).text
        result = await web.post(login_url, data={"id_number": "alice", "password": "secret"})
        assert result.headers["location"] == "/companion"
        html = {"accept": "text/html"}
        assert (await web.get("/companion", headers=html)).status_code == 200
        assert (await web.get("/", headers=html)).headers["location"] != "/companion"
        old = await grant()
        current = await grant()
        assert (await redeem(old)).status_code == 403
        assert (await redeem({**current, "code": "bad"})).status_code == 403
        assert (await redeem(current)).status_code == 403
        current = await grant()
        paired = await redeem(current)
        assert paired.status_code == 200 and "no-store" in paired.headers["cache-control"]
        token = paired.json()["pairing_token"]
        assert (await web.get("/", headers=html)).headers["location"] == "/companion"
        assert (await redeem(current)).status_code == 403
        assert (await redeem(await grant("start"))).status_code == 403
        assert (await redeem(await grant("start"), token)).json() == {"status": "ok"}
        pending = await grant()
        await web.post("/logout")
        assert (await redeem(pending)).status_code == 403
        await login("bob")
        assert (await redeem(await grant("start"), token)).status_code == 403
        await web.post("/logout")
        await login("alice")
        pending = await grant()
        await web.delete("/api/me/companion/pair")
        assert (await redeem(pending)).status_code == 403
        assert (await redeem(await grant("start"), token)).status_code == 403


def test_expired_activation_cannot_be_redeemed() -> None:
    from app.companion.activation import ActivationStore

    store = ActivationStore()
    store.ttl = -1
    handle, code = store.create("alice", "session", pair=True)
    assert store.consume(handle, code) is None


async def test_web_stop_forwards_to_companion_and_aborts_pending_rpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import httpx
    from sqlalchemy import select
    from app.db.models import AuditLog

    monkeypatch.setenv(KEY_ENV, KEY)
    presets_dir = _write_preset(tmp_path / "presets")
    cfg = _settings(tmp_path, presets_dir=presets_dir)
    engine = _FakeNetworkEngine()

    async def _always_ready(_endpoint: Endpoint) -> bool:
        return True

    backend = DockerBackend(
        cfg,
        client_factory=engine.client,
        readiness=_always_ready,
        gateway_secret=resolve_gateway_secret(cfg),
    )
    auth = _StubAuth()

    upstream_calls: list[tuple[str, str]] = []

    def _dsh_handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append((request.method, request.url.path))
        if request.url.path == "/" and "token=" in str(request.url):
            return httpx.Response(
                303,
                headers={"set-cookie": "dsh-auth-1=ok; Path=/"},
                stream=httpx.ByteStream(b""),
            )
        if request.url.path == "/api/session/cancel":
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=httpx.ByteStream(b'{"type":"server-response","result":{"ok":true}}'),
            )
        return httpx.Response(200, stream=httpx.ByteStream(b""))

    proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(_dsh_handler))
    app = create_app(
        cfg,
        auth=auth,
        runtime=backend,
        preset_injector=PresetInjector(PresetManager(presets_dir), tmp_path / "rendered"),
        proxy_http_client=proxy_client,
        docker_ping=lambda: asyncio.sleep(0),
    )

    sent_frames: list[dict[str, object]] = []

    async def _send(text: str) -> None:
        sent_frames.append(json.loads(text))

    async def _close(_code: int, _reason: str) -> None:
        return None

    async with app.router.lifespan_context(app):
        token = app.state.sessions.issue("alice")
        headers = {"host": "portal.local", "origin": "https://portal.local"}
        cookies = {cfg.effective_cookie_name: token}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://portal.local",
            cookies=cookies,
        ) as client:
            pair_resp = await client.post("/api/me/companion/pair", headers=headers)
            assert pair_resp.status_code == 200

            launch_resp = await client.post("/api/me/container/launch", headers=headers)
            assert launch_resp.status_code == 200

            container = engine.containers_store["dsh-user-alice"]
            comp_token = container.kwargs["environment"][COMPANION_TOKEN_ENV]
            session = CompanionSession(
                user_id="alice",
                device_id=1,
                platform="windows",
                device_name="alice-win",
                slots=frozenset({"fs", "browser"}),
                send_text=_send,
                close=_close,
                connected_at=0.0,
                last_seen_monotonic=0.0,
            )
            await app.state.companion.bridge.register(session)

            async with _client_with_ip(app, container.ip_address) as internal_client:
                rpc_task = asyncio.create_task(
                    internal_client.post(
                        "/internal/mcp/companion/alice/browser",
                        headers={"Authorization": f"Bearer {comp_token}"},
                        json={
                            "jsonrpc": "2.0",
                            "id": 77,
                            "method": "tools/call",
                            "params": {"name": "browser_navigate", "arguments": {"url": "http://intranet"}},
                        },
                    )
                )
                while not any(f.get("type") == "req" for f in sent_frames):
                    await asyncio.sleep(0.01)

                cancel_resp = await client.post(
                    "/u/alice/api/session/cancel",
                    headers=headers,
                    json={"type": "client-request", "method": "session/cancel", "payload": {"args": {"sessionId": "s1"}}},
                )
                assert cancel_resp.status_code == 200
                rpc_resp = await rpc_task
                assert rpc_resp.status_code == 200
                assert rpc_resp.json()["result"]["isError"] is True
                assert COMPANION_STOP_GUIDANCE in rpc_resp.json()["result"]["content"][0]["text"]

            assert any(f.get("type") == "stop" and f.get("reason") == "web_stop" for f in sent_frames)
            assert ("POST", "/api/session/cancel") in upstream_calls

            async with app.state.database.session_factory() as db_session:
                rows = (
                    await db_session.execute(
                        select(AuditLog).where(AuditLog.action == "companion.web_stop")
                    )
                ).scalars().all()
                assert len(rows) == 1
    await proxy_client.aclose()


# ---------------------------------------------------------------------------
# 8. A slot the companion was not started with
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_slot_the_companion_does_not_offer_is_a_server_with_no_tools() -> None:
    """DSH's MCP client gives up on a connection whose first ``tools/list`` fails.

    The companion started with ``--no-browser`` (or an older build) while the gateway renders a
    ``browser`` row: that row must answer as connected-with-no-tools, never as an error.
    """
    bridge = CompanionBridge()
    sent: list[str] = []

    async def _send(text: str) -> None:
        sent.append(text)

    async def _close(_code: int, _reason: str) -> None:
        return None

    await bridge.register(
        CompanionSession(
            user_id="alice",
            device_id=1,
            platform="windows",
            device_name="",
            slots=frozenset({"fs"}),
            send_text=_send,
            close=_close,
            connected_at=0.0,
            last_seen_monotonic=0.0,
        )
    )

    listed, _ = await bridge.handle_rpc(
        "alice", "browser", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    )
    assert listed == {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}

    called, _ = await bridge.handle_rpc(
        "alice",
        "browser",
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "browser_navigate", "arguments": {}},
        },
    )
    assert called["result"]["isError"] is True
    assert "没有启用这项能力" in called["result"]["content"][0]["text"]
    assert "--no-browser" in called["result"]["content"][0]["text"]

    # The slot the companion does offer is untouched: its requests still travel.
    pinged, _ = await bridge.handle_rpc("alice", "browser", {"jsonrpc": "2.0", "method": "ping"})
    assert pinged is None  # a notification has nothing to answer
    await bridge.handle_rpc(
        "alice", "fs", {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}
    )
    assert len(sent) == 1 and '"slot": "fs"' in sent[0]
    await bridge.aclose()


# ---------------------------------------------------------------------------
# 9. Dynamic custom slots declared via companion mcpServers / hello.slots
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dynamic_custom_slots_render_route_and_reject_invalid_names(
    tmp_path: Path, database: Database
) -> None:
    runtime = _FakeNetworkRuntime()
    cfg = _settings(tmp_path)
    app = create_app(cfg, database=database, auth=_StubAuth(), runtime=runtime)
    async with app.router.lifespan_context(app):
        companion: CompanionService = app.state.companion
        bridge = companion.bridge
        secret = companion.gateway_secret
        runtime.identities["alice"] = ContainerNetworkIdentity(
            user_id="alice", ip_address="172.18.0.10", role="default", shell_id="sh-alice"
        )
        tok_alice = derive_container_token(
            secret,
            purpose="companion",
            user_id="alice",
            role="default",
            source_type="user",
            shell_id="sh-alice",
        )
        await companion.issue_pairing("alice", platform="windows")

        sent: list[dict[str, Any]] = []

        async def _send(text: str) -> None:
            frame = json.loads(text)
            sent.append(frame)
            if frame.get("type") == "req" and frame.get("slot") == "my-db":
                await bridge.handle_client_message(
                    session,
                    json.dumps(
                        {
                            "type": "res",
                            "id": frame["id"],
                            "message": {
                                "jsonrpc": "2.0",
                                "id": frame["message"]["id"],
                                "result": {"tools": [{"name": "query_sql"}]},
                            },
                        }
                    ),
                )

        async def _close(_code: int, _reason: str) -> None:
            return None

        session = CompanionSession(
            user_id="alice",
            device_id=1,
            platform="windows",
            device_name="dev-pc",
            slots=frozenset(),
            send_text=_send,
            close=_close,
            connected_at=0.0,
            last_seen_monotonic=0.0,
        )
        await bridge.register(session)

        # Invalid slot names or > 16 slots are rejected on hello.
        with pytest.raises(CompanionProtocolError):
            await bridge.handle_client_message(
                session, json.dumps({"type": "hello", "platform": "windows", "slots": ["BAD_SLOT"]})
            )
        with pytest.raises(CompanionProtocolError):
            await bridge.handle_client_message(
                session,
                json.dumps(
                    {
                        "type": "hello",
                        "platform": "windows",
                        "slots": [f"s-{i}" for i in range(17)],
                    }
                ),
            )

        # Valid custom slot is accepted, rendered into per-user MCP specs, and routable.
        await bridge.handle_client_message(
            session,
            json.dumps({"type": "hello", "platform": "windows", "slots": ["fs", "my-db"]}),
        )
        specs = await companion.container_mcp_specs("alice")
        assert [spec.slot for spec in specs] == ["fs", "browser", "my-db"]
        assert specs[2].url == "http://gateway:8080/internal/mcp/companion/alice/my-db"

        # Forged caller probing a custom slot gets 403 (never 404 slot-existence oracle).
        async with _client_with_ip(app, "172.18.0.10") as alice_client:
            r_forged = await alice_client.post(
                "/internal/mcp/companion/alice/my-db",
                headers={"Authorization": "Bearer owht_0000"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_forged.status_code == 403

            # Verified container calls custom slot over reverse WSS.
            r_ok = await alice_client.post(
                "/internal/mcp/companion/alice/my-db",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["result"]["tools"] == [{"name": "query_sql"}]

            # Companion disconnects -> known custom slot still gives readable offline guidance (not 404).
            bridge.unregister("alice", session)
            r_off = await alice_client.post(
                "/internal/mcp/companion/alice/my-db",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "query_sql", "arguments": {}},
                },
            )
            assert r_off.status_code == 200
            assert r_off.json()["result"]["isError"] is True
            assert "本地伴侣未连接" in r_off.json()["result"]["content"][0]["text"]

            # Never-advertised slot still returns 404 for verified container.
            r_unknown = await alice_client.post(
                "/internal/mcp/companion/alice/never-declared",
                headers={"Authorization": f"Bearer {tok_alice}"},
                json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
            )
            assert r_unknown.status_code == 404

        # Revoking pairing clears remembered custom slots.
        await companion.revoke_pairing("alice")
        assert bridge.known_slots("alice") == ()
