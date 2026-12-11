"""Layer-6 acceptance: default create_app assembly, TLS/proxy headers, redaction, and static infra contracts."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient

from app.auth.base import AuthProvider, UserIdentity
from app.config import Settings
from app.db.database import Database
from app.main import create_app, redact_secrets
from app.proxy.handshake import HandshakeManager
from app.proxy.http_proxy import HttpProxy
from app.proxy.ws_proxy import WsProxy
from app.runtime.base import Endpoint, InMemoryStateStore, ManagedContainer, RuntimeBackend
from app.runtime.docker_backend import DockerBackend

REPO_ROOT = Path(__file__).resolve().parents[2]


class _StaticAuth(AuthProvider):
    def __init__(self) -> None:
        self.user = UserIdentity("alice", "alice", "default", False)

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        if username == "alice" and password == "secret":
            return self.user
        return None

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        return self.user if user_id == "alice" else None


class _StubRuntime(RuntimeBackend):
    def __init__(self) -> None:
        self.closed = False

    async def ensure_running(self, user_id: str, *, role: str, spec: object) -> Endpoint:
        return Endpoint("127.0.0.1", 3080)

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        return None

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        return None

    async def read_tail_logs(self, user_id: str, lines: int = 2000) -> str:
        return ""

    async def stop(self, user_id: str) -> None:
        return None

    async def remove(self, user_id: str) -> None:
        return None

    async def list_managed(self) -> list[ManagedContainer]:
        return []

    async def ping(self) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_create_app_assembles_default_docker_backend_and_proxy(
    tmp_path: Path, database: Database
) -> None:
    settings = Settings(
        data_dir=tmp_path,
        cookie_secure=True,
        public_origin="https://portal.local:8443",
    )
    app = create_app(settings, database=database)
    assert isinstance(app.state.runtime, DockerBackend)
    assert isinstance(app.state.handshake, HandshakeManager)
    assert isinstance(app.state.http_proxy, HttpProxy)
    assert isinstance(app.state.ws_proxy, WsProxy)
    assert app.state.user_launches == {}

    closed = False
    original_aclose = app.state.runtime.aclose

    async def tracked_aclose() -> None:
        nonlocal closed
        closed = True
        await original_aclose()

    app.state.runtime.aclose = tracked_aclose  # type: ignore[method-assign]

    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://portal.local:8443"
        ) as client:
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

    assert closed is True


@pytest.mark.asyncio
async def test_secure_cookie_and_non_default_port_same_origin(
    tmp_path: Path, database: Database
) -> None:
    settings = Settings(
        data_dir=tmp_path,
        cookie_secure=True,
        public_origin="https://portal.local:8443",
    )
    runtime = _StubRuntime()
    app = create_app(
        settings,
        database=database,
        auth=_StaticAuth(),
        runtime=runtime,
        state_store=InMemoryStateStore(),
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://portal.local:8443"
        ) as client:
            # Cross-port write must be rejected by SameOriginMiddleware.
            bad = await client.post(
                "/login",
                json={"id_number": "alice", "password": "secret"},
                headers={"origin": "https://portal.local"},
            )
            assert bad.status_code == 403

            ok = await client.post(
                "/login",
                json={"id_number": "alice", "password": "secret"},
                headers={"origin": "https://portal.local:8443"},
            )
            assert ok.status_code == 200
            set_cookie = ok.headers["set-cookie"]
            assert "__Host-openharness_session=" in set_cookie
            assert "Secure" in set_cookie
            assert "HttpOnly" in set_cookie

            me = await client.get("/api/me")
            assert me.status_code == 200
            assert me.json()["user_id"] == "alice"

    assert runtime.closed is True


def test_redact_secrets_masks_tokens_cookies_and_keys() -> None:
    raw = (
        "url=http://127.0.0.1/?token=secret-tok "
        "Cookie: dsh-auth-sid=abc123; __Host-openharness_session=xyz999 "
        "Authorization: Bearer tok.part.sig key=sk-1234567890abcdef"
    )
    cleaned = redact_secrets(raw)
    assert "secret-tok" not in cleaned
    assert "abc123" not in cleaned
    assert "xyz999" not in cleaned
    assert "tok.part.sig" not in cleaned
    assert "sk-1234567890abcdef" not in cleaned
    assert "[REDACTED]" in cleaned


@pytest.mark.asyncio
async def test_unhandled_exception_handler_redacts_json_and_html(
    tmp_path: Path, database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(data_dir=tmp_path, cookie_secure=True)
    app = create_app(settings, database=database, auth=_StaticAuth(), runtime=_StubRuntime())
    boom_router = APIRouter()

    @boom_router.get("/__test_boom")
    async def _boom() -> None:
        raise RuntimeError(
            "failed dialing http://127.0.0.1/?token=leaked-tok "
            "cookie=dsh-auth-sid=leaked-cookie sk-secretkey123456"
        )

    app.include_router(boom_router)

    caplog.set_level(logging.ERROR)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://portal.local",
        ) as client:
            r_json = await client.get("/__test_boom?token=query-secret")
            assert r_json.status_code == 500
            assert r_json.json() == {"detail": "internal server error"}
            assert "leaked-tok" not in r_json.text
            assert "leaked-cookie" not in r_json.text
            assert "sk-secretkey123456" not in r_json.text

            r_html = await client.get("/__test_boom", headers={"accept": "text/html"})
            assert r_html.status_code == 500
            assert "服务内部错误" in r_html.text
            assert "leaked-tok" not in r_html.text

    assert "leaked-tok" not in caplog.text
    assert "leaked-cookie" not in caplog.text
    assert "query-secret" not in caplog.text
    assert "sk-secretkey123456" not in caplog.text


def test_nginx_and_compose_dev_static_contracts() -> None:
    nginx_conf = (REPO_ROOT / "deploy" / "nginx" / "dsh-portal.conf").read_text(encoding="utf-8")
    for required in (
        "listen 443 ssl;",
        "client_max_body_size 300m;",
        "proxy_read_timeout 3600s;",
        "proxy_buffering off;",
        "gzip off;",
        "rate=30r/m;",
        "proxy_set_header X-Forwarded-Proto $scheme;",
        "proxy_set_header Host $http_host;",
        "proxy_pass http://openharness_gateway;",
    ):
        assert required in nginx_conf
    assert "proxy_pass http://openharness_gateway/;" not in nginx_conf

    compose = yaml.safe_load(
        (REPO_ROOT / "deploy" / "docker-compose.dev.yml").read_text(encoding="utf-8")
    )
    proxy_env = compose["services"]["docker-socket-proxy"]["environment"]
    assert str(proxy_env["EXEC"]) == "0"
    gw_env = compose["services"]["gateway"]["environment"]
    assert str(gw_env["COOKIE_SECURE"]).lower() == "true"
    assert str(gw_env["MAX_BODY_MB"]) == "300"
    assert "RUNTIME_NETWORK_MODE" not in gw_env  # docker_network is the only mode
    assert "LLM_PROXY_ENABLED" not in gw_env  # superseded by LLM_METERING_ENABLED
    assert compose["services"]["gateway"]["stop_grace_period"] == "20s"
    assert compose["networks"]["docker_ctl"]["internal"] is True

    dockerfile = (REPO_ROOT / "docker" / "gateway" / "Dockerfile").read_text(encoding="utf-8")
    assert "--timeout-graceful-shutdown" in dockerfile


def test_gen_self_signed_cert_generates_san_and_respects_existing(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "gen_self_signed_cert.py"
    first = subprocess.run(
        [sys.executable, str(script), "--out-dir", str(tmp_path), "--san", "DNS:test.internal"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "Generated self-signed certificate" in first.stdout
    cert_path = tmp_path / "portal.crt"
    key_path = tmp_path / "portal.key"
    assert cert_path.is_file() and key_path.is_file()
    initial_cert = cert_path.read_bytes()

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        from gen_self_signed_cert import find_openssl  # type: ignore[import-not-found]
    finally:
        sys.path.pop(0)
    inspect = subprocess.run(
        [find_openssl(), "x509", "-in", str(cert_path), "-noout", "-text"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "DNS:localhost" in inspect.stdout
    assert "DNS:portal.local" in inspect.stdout
    assert "DNS:test.internal" in inspect.stdout
    assert "IP Address:127.0.0.1" in inspect.stdout

    # Without --force, existing files are preserved.
    second = subprocess.run(
        [sys.executable, str(script), "--out-dir", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "Existing certificate kept" in second.stdout
    assert cert_path.read_bytes() == initial_cert
