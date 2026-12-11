"""Layer-2 acceptance: opaque sessions, uniform 401, cross-site 403, AuthProvider swap."""

from __future__ import annotations

import asyncio
import base64
import hmac
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests._identity_fixtures import account_fields, id_number_for
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.auth.base import (
    AuthProvider,
    UserIdentity,
    is_dns1123_label,
)
from app.auth.session import same_origin
from app.auth.external_sso import ExternalSSOAuth
from app.auth.local_db import LocalDBAuth
from app.auth.passwords import Argon2Hasher, ScryptHasher
from app.auth.proxy_header import ProxyHeaderAuth
from app.auth.session import SessionStore
from app.config import Settings
from app.db.database import create_database
from app.db.models import AuditLog, User
from app.main import create_app

GATEWAY_DIR = Path(__file__).resolve().parents[1]
PASSWORD = "correct-horse-battery"
ORIGIN = {"origin": "http://testserver"}


class RecordingHasher:
    """Stand-in hasher so login tests do not pay argon2 on every case."""

    def __init__(self) -> None:
        self.hashes = 0
        self.verifies = 0
        self.threads: list[int] = []

    def hash(self, password: str) -> str:
        self.hashes += 1
        self.threads.append(threading.get_ident())
        return "plain$" + password

    def verify(self, password: str, hashed: str) -> bool:
        self.verifies += 1
        self.threads.append(threading.get_ident())
        return hmac.compare_digest(hashed, "plain$" + password)


class SlowVerify:
    """Blocks inside verify. Used to prove that work is off the event loop."""

    def __init__(self) -> None:
        self.entered = threading.Event()

    def hash(self, password: str) -> str:
        return "slow$" + password

    def verify(self, password: str, hashed: str) -> bool:
        self.entered.set()
        time.sleep(0.5)
        return hmac.compare_digest(hashed, "slow$" + password)


class FakeAuth(AuthProvider):
    def __init__(self) -> None:
        self.calls = 0
        self.identity = UserIdentity("alice", "**************" + id_number_for("alice")[-4:], "default", False)

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        self.calls += 1
        if username == id_number_for("alice") and password == PASSWORD:
            return self.identity
        return None

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        if user_id == self.identity.user_id:
            return self.identity
        return None


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = {
        "data_dir": tmp_path / "data",
        "allow_insecure_cookies": True,
        "_env_file": None,
    }
    data.update(overrides)
    return Settings(**data)


def _database(tmp_path: Path):
    return create_database(f"sqlite+aiosqlite:///{(tmp_path / 'auth.db').as_posix()}")


def _token_nbytes(token: str) -> int:
    pad = "=" * (-len(token) % 4)
    return len(base64.urlsafe_b64decode(token + pad))


# --- pure helpers -------------------------------------------------------------


def test_same_origin_compares_host_and_fails_closed() -> None:
    assert same_origin("testserver", "http://testserver")
    assert same_origin("portal.local", None, "https://portal.local/login")
    assert same_origin("127.0.0.1:8080", "http://127.0.0.1:8080/login")
    assert same_origin("portal.local:443", "https://portal.local/login")
    assert same_origin("portal.local", "https://portal.local:443")
    assert same_origin("portal.local", "http://portal.local:80")
    assert not same_origin("portal.local", "https://portal.local:8443")
    assert not same_origin("testserver", "http://testserver:99999")
    assert not same_origin("testserver", "http://testserver:abc")
    assert not same_origin("testserver", "http://[testserver")
    assert not same_origin("testserver", None, "http://testserver:99999/login")
    assert not same_origin("testserver", "http://evil.example")
    assert not same_origin("127.0.0.1:8080", "http://127.0.0.1")
    assert not same_origin("testserver", "null")
    assert not same_origin("testserver", None, None)
    assert not same_origin(None, "http://testserver")


def test_session_token_is_32_bytes_and_expires() -> None:
    now = {"at": datetime(2026, 12, 5, tzinfo=timezone.utc)}
    store = SessionStore(timedelta(days=7), clock=lambda: now["at"])
    token = store.issue("alice")
    assert _token_nbytes(token) == 32
    assert store.get_user_id(token) == "alice"
    now["at"] += timedelta(days=7, seconds=1)
    fresh = store.issue("bob")
    assert token not in store._items
    assert store.get_user_id(token) is None
    assert store.get_user_id(fresh) == "bob"


def test_scrypt_and_argon2_roundtrip() -> None:
    for hasher in (ScryptHasher(), Argon2Hasher()):
        encoded = hasher.hash(PASSWORD)
        assert hasher.verify(PASSWORD, encoded)
        assert not hasher.verify("wrong-password", encoded)
        assert not hasher.verify(PASSWORD, "not-a-hash")
    assert ScryptHasher().hash(PASSWORD).startswith("scrypt$14$")
    assert Argon2Hasher().hash(PASSWORD).startswith("$argon2id$")


# --- LocalDBAuth ---------------------------------------------------------------


pytestmark = pytest.mark.usefixtures("named_test_accounts")


async def test_password_work_runs_outside_the_event_loop(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    hasher = RecordingHasher()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=hasher)
    try:
        await auth.create_user(**account_fields("alice"), password=PASSWORD, role="default")
        assert await auth.authenticate(id_number_for("alice"), "wrong-password") is None
        assert hasher.threads
        assert threading.get_ident() not in hasher.threads
    finally:
        await database.dispose()


async def test_login_failures_are_indistinguishable_and_keep_the_password_out_of_audit(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    await database.create_all()
    hasher = RecordingHasher()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=hasher)
    try:
        await auth.create_user(**account_fields("alice"), password=PASSWORD, role="default")
        missing = await auth.authenticate(id_number_for("nobody"), "wrong-password")
        wrong = await auth.authenticate(id_number_for("alice"), "wrong-password")
        assert missing is None and wrong is None
        # dummy hash + account hash during create; each failure verifies once.
        assert hasher.verifies == 2
        async with database.session_factory() as session:
            rows = (await session.scalars(select(AuditLog))).all()
        assert rows
        assert {row.action for row in rows} == {"auth.login_failed"}
        blob = " ".join(row.target or "" for row in rows)
        assert PASSWORD not in blob
        assert all(row.detail is None for row in rows)
    finally:
        await database.dispose()


async def test_successful_login_records_audit_without_the_password(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=RecordingHasher())
    try:
        created = await auth.create_user(**account_fields("alice"), password=PASSWORD, role="dev")
        assert created.user_id == "alice"
        identity = await auth.authenticate(id_number_for("alice"), PASSWORD)
        assert identity == created
        async with database.session_factory() as session:
            row = await session.scalar(select(AuditLog).where(AuditLog.action == "auth.login"))
            user = await session.scalar(select(User).where(User.id == "alice"))
        assert row is not None and row.detail is None and PASSWORD not in (row.target or "")
        assert user is not None and user.last_login_at is not None
    finally:
        await database.dispose()


async def test_disabled_user_cannot_log_in_and_loses_an_existing_session(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=RecordingHasher())
    try:
        await auth.create_user(
            **account_fields("alice"),
            password=PASSWORD,
            role="default",
            is_disabled=True,
        )
        disabled = await auth.authenticate(id_number_for("alice"), PASSWORD)
        wrong = await auth.authenticate(id_number_for("alice"), "wrong-password")
        assert disabled is None and wrong is None

        bob = await auth.create_user(**account_fields("bob"), password=PASSWORD, role="default")
        assert await auth.authenticate(id_number_for("bob"), PASSWORD) == bob
        async with database.session_factory() as session:
            row = await session.scalar(select(User).where(User.id == bob.user_id))
            assert row is not None
            row.is_disabled = True
            await session.commit()
        assert await auth.get_identity(bob.user_id) is None
        assert await auth.authenticate(id_number_for("bob"), PASSWORD) is None

        async with database.session_factory() as session:
            actions = (await session.scalars(select(AuditLog.action))).all()
        assert "auth.login_disabled" in actions
        assert "auth.login" in actions
    finally:
        await database.dispose()


async def test_disabled_login_returns_the_same_401_as_a_wrong_password(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=RecordingHasher())
    await auth.create_user(
        **account_fields("alice"),
        password=PASSWORD,
        role="default",
        is_disabled=True,
    )
    app = _app(tmp_path, database, auth)
    transport = ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                disabled = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": PASSWORD},
                    headers=ORIGIN,
                )
                wrong = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": "wrong-password"},
                    headers=ORIGIN,
                )
                assert disabled.status_code == wrong.status_code == 401
                assert disabled.content == wrong.content
                assert "set-cookie" not in disabled.headers
    finally:
        await database.dispose()


async def test_bootstrap_admin_runs_once(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    settings = _settings(
        tmp_path,
        bootstrap_admin_id_number=id_number_for("admin"),
        bootstrap_admin_password=PASSWORD,
    )
    auth = LocalDBAuth(database, settings, hasher=RecordingHasher())
    try:
        first = await auth.bootstrap_admin()
        second = await auth.bootstrap_admin()
        assert first is not None and first.is_admin and first.role == "admin"
        assert second is None
        assert await auth.authenticate(id_number_for("admin"), PASSWORD) is not None
        async with database.session_factory() as session:
            count = await session.scalar(select(func.count()).select_from(User))
        assert count == 1
    finally:
        await database.dispose()


# --- HTTP surface --------------------------------------------------------------


def _app(tmp_path: Path, database, auth: AuthProvider, sessions: SessionStore | None = None):
    return create_app(
        _settings(tmp_path),
        database=database,
        docker_ping=_noop_ping,
        auth=auth,
        sessions=sessions,
    )


async def _noop_ping() -> None:
    return None


async def test_login_replaces_the_previous_session(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=RecordingHasher())
    await auth.create_user(**account_fields("alice"), password=PASSWORD, role="default")
    sessions = SessionStore(timedelta(days=7))
    app = _app(tmp_path, database, auth, sessions)
    transport = ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                first = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": PASSWORD},
                    headers=ORIGIN,
                )
                second = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": PASSWORD},
                    headers=ORIGIN,
                )
        first_token = first.cookies["openharness_session"]
        second_token = second.cookies["openharness_session"]
        assert first_token != second_token
        assert sessions.get_user_id(first_token) is None
        assert sessions.get_user_id(second_token) == "alice"
    finally:
        await database.dispose()


async def test_password_checks_share_a_concurrency_limit(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()

    class _Gate:
        def __init__(self) -> None:
            self.current = 0
            self.max_seen = 0
            self._lock = threading.Lock()

        def hash(self, password: str) -> str:
            return "plain$" + password

        def verify(self, password: str, hashed: str) -> bool:
            with self._lock:
                self.current += 1
                self.max_seen = max(self.max_seen, self.current)
            time.sleep(0.05)
            with self._lock:
                self.current -= 1
            return False

    gate = _Gate()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=gate, hash_concurrency=1)
    try:
        await auth.warmup()
        await asyncio.gather(
            auth.authenticate(id_number_for("nobody"), PASSWORD),
            auth.authenticate(id_number_for("nobody"), "other-password"),
        )
        assert gate.max_seen == 1
    finally:
        await database.dispose()


async def test_login_logout_and_uniform_401(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=RecordingHasher())
    await auth.create_user(**account_fields("alice"), password=PASSWORD, role="default")
    app = _app(tmp_path, database, auth)
    transport = ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                missing = await client.post(
                    "/login",
                    json={"id_number": id_number_for("nobody"), "password": "wrong-password"},
                    headers=ORIGIN,
                )
                wrong = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": "wrong-password"},
                    headers=ORIGIN,
                )
                assert missing.status_code == wrong.status_code == 401
                assert missing.content == wrong.content
                assert missing.json() == {"detail": "invalid credentials"}
                assert "set-cookie" not in missing.headers

                page = await client.get("/login")
                assert page.status_code == 200
                assert 'action="/login"' in page.text

                ok = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": PASSWORD},
                    headers=ORIGIN,
                )
                assert ok.status_code == 200
                assert ok.json()["user_id"] == "alice"
                cookie = ok.headers["set-cookie"].lower()
                assert "openharness_session=" in cookie
                assert "__host-" not in cookie
                assert "httponly" in cookie
                assert "samesite=lax" in cookie
                assert "path=/" in cookie
                assert "domain=" not in cookie
                assert "secure" not in cookie

                me = await client.get("/api/me")
                assert me.status_code == 200
                assert me.json()["role"] == "default"

                logged_out = await client.post("/logout", headers=ORIGIN)
                assert logged_out.status_code == 204
                assert (await client.get("/api/me")).status_code == 401
    finally:
        await database.dispose()


async def test_cross_site_writes_are_403_before_authentication(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    fake = FakeAuth()
    app = _app(tmp_path, database, fake)
    transport = ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                cross = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": PASSWORD},
                    headers={"origin": "http://evil.example"},
                )
                assert cross.status_code == 403
                assert cross.json() == {"detail": "cross-origin request rejected"}
                assert fake.calls == 0

                missing_headers = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": PASSWORD},
                )
                assert missing_headers.status_code == 403
                assert fake.calls == 0

                for origin in ("http://testserver:99999", "http://testserver:abc"):
                    malformed = await client.post(
                        "/login",
                        json={"id_number": id_number_for("alice"), "password": PASSWORD},
                        headers={"origin": origin},
                    )
                    assert malformed.status_code == 403
                assert fake.calls == 0

                via_referer = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": "nope"},
                    headers={"referer": "http://testserver/login"},
                )
                assert via_referer.status_code == 401
                assert fake.calls == 1
    finally:
        await database.dispose()


async def test_login_hash_does_not_block_the_event_loop(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    slow = SlowVerify()
    auth = LocalDBAuth(database, _settings(tmp_path), hasher=slow)
    app = _app(tmp_path, database, auth)
    transport = ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                login_task = client.post(
                    "/login",
                    json={"id_number": id_number_for("nobody"), "password": PASSWORD},
                    headers=ORIGIN,
                )

                async def _login():
                    return await login_task

                import asyncio

                task = asyncio.create_task(_login())
                waited = time.perf_counter()
                assert await asyncio.to_thread(slow.entered.wait, 2)
                assert time.perf_counter() - waited < 0.3
                health = await client.get("/healthz")
                assert health.status_code == 200
                assert (await task).status_code == 401
    finally:
        await database.dispose()


async def test_secure_cookie_uses_the_host_prefix(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    auth = LocalDBAuth(
        database,
        _settings(tmp_path, cookie_secure=True, allow_insecure_cookies=False),
        hasher=RecordingHasher(),
    )
    await auth.create_user(**account_fields("alice"), password=PASSWORD, role="default")
    app = create_app(
        _settings(tmp_path, cookie_secure=True, allow_insecure_cookies=False),
        database=database,
        docker_ping=_noop_ping,
        auth=auth,
    )
    transport = ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                ok = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": PASSWORD},
                    headers=ORIGIN,
                )
        header = ok.headers["set-cookie"]
        lowered = header.lower()
        assert header.startswith("__Host-openharness_session=")
        assert "secure" in lowered
        assert "httponly" in lowered
        assert "path=/" in lowered
        assert "domain=" not in lowered
    finally:
        await database.dispose()


async def test_fake_provider_serves_login_without_touching_the_user_table(tmp_path: Path) -> None:
    database = _database(tmp_path)
    await database.create_all()
    fake = FakeAuth()
    app = _app(tmp_path, database, fake)
    transport = ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                ok = await client.post(
                    "/login",
                    json={"id_number": id_number_for("alice"), "password": PASSWORD},
                    headers=ORIGIN,
                )
                assert ok.status_code == 200
                assert ok.json() == {
                    "user_id": "alice",
                    "id_number_masked": "**************" + id_number_for("alice")[-4:],
                    "role": "default",
                    "is_admin": False,
                }
                assert (await client.get("/api/me")).json()["user_id"] == "alice"
        async with database.session_factory() as session:
            count = await session.scalar(select(func.count()).select_from(User))
        assert count == 0
    finally:
        await database.dispose()


def test_cross_site_websocket_is_403_and_same_origin_echoes(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), docker_ping=_noop_ping, auth=FakeAuth())
    _mount_ws_probe(app)
    with TestClient(app) as client:
        login = client.post(
            "/login",
            json={"id_number": id_number_for("alice"), "password": PASSWORD},
            headers={"origin": "http://testserver"},
        )
        assert login.status_code == 200
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect("/_test/ws", headers={"origin": "http://evil.example"}):
                pass
        assert denied.value.status_code == 403
        assert denied.value.json() == {"detail": "cross-origin request rejected"}

        with client.websocket_connect(
            "/_test/ws", headers={"origin": "http://testserver"}
        ) as socket:
            socket.send_text("ping")
            assert socket.receive_text() == "ping"


def _mount_ws_probe(app) -> None:
    """Test-only socket. Production routes do not expose an echo endpoint."""

    @app.websocket("/_test/ws")
    async def probe(websocket: WebSocket) -> None:
        settings = websocket.app.state.settings
        token = websocket.cookies.get(settings.effective_cookie_name)
        user_id = websocket.app.state.sessions.get_user_id(token)
        identity = None
        if user_id is not None:
            identity = await websocket.app.state.auth.get_identity(user_id)
        if identity is None:
            websocket.app.state.sessions.revoke(token)
            await websocket.send_denial_response(
                JSONResponse({"detail": "unauthenticated"}, status_code=401)
            )
            return
        await websocket.accept()
        try:
            message = await websocket.receive_text()
        except WebSocketDisconnect:
            return
        await websocket.send_text(message)


def test_routes_do_not_import_the_user_table_or_docker() -> None:
    app_dir = GATEWAY_DIR / "app"
    offenders: list[str] = []
    for layer in ("routes", "proxy", "auth", "presets"):
        for path in (app_dir / layer).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if layer in {"routes", "proxy"} and (
                "app.db" in text or re.search(r"^\s*(?:import docker\b|from docker\b)", text, re.M)
            ):
                offenders.append(path.relative_to(app_dir).as_posix())
            if layer in {"auth", "presets"} and re.search(
                r"^\s*(?:import docker\b|from docker\b)", text, re.M
            ):
                offenders.append(path.relative_to(app_dir).as_posix())
    assert offenders == []
    auth_routes = (app_dir / "routes" / "auth.py").read_text(encoding="utf-8")
    assert "/api/ws" not in auth_routes
    assert "@router.websocket" not in auth_routes


async def test_phase2_auth_adapters_are_not_implemented() -> None:
    with pytest.raises(NotImplementedError):
        await ProxyHeaderAuth().authenticate("a", "b")
    with pytest.raises(NotImplementedError):
        await ExternalSSOAuth().get_identity("a")


def test_settings_accept_the_password_hasher_switch(tmp_path: Path) -> None:
    assert _settings(tmp_path).password_hasher == "argon2id"
    assert _settings(tmp_path, password_hasher="scrypt").password_hasher == "scrypt"
    with pytest.raises(ValidationError):
        _settings(tmp_path, password_hasher="md5")
