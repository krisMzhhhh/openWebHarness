"""Layer-1 acceptance: Settings guardrails, SQLite WAL base, health probes."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, text

from app.config import Settings, clear_settings_cache
from app.db.database import create_database
from app.db.models import AuditLog, Role, User
from app.main import create_app


@pytest.fixture(autouse=True)
def _clear_settings() -> None:
    clear_settings_cache()
    yield
    clear_settings_cache()


def test_settings_reject_insecure_cookies_by_default(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="insecure cookies"):
        Settings(data_dir=tmp_path, cookie_secure=False, allow_insecure_cookies=False)


def test_settings_reject_max_body_below_300(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="MAX_BODY_MB"):
        Settings(
            data_dir=tmp_path,
            allow_insecure_cookies=True,
            max_body_mb=32,
        )


def test_settings_ok_with_explicit_insecure_or_secure(tmp_path: Path) -> None:
    insecure = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    assert insecure.max_body_mb == 300
    assert insecure.max_body_bytes == 300 * 1024 * 1024
    assert insecure.effective_cookie_name == "openharness_session"
    assert insecure.database_url.startswith("sqlite+aiosqlite:///")

    secure = Settings(data_dir=tmp_path, cookie_secure=True)
    assert secure.effective_cookie_name == "__Host-openharness_session"


@pytest.mark.asyncio
async def test_database_creates_three_tables_and_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "openharness.db"
    database = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    await database.create_all()

    async with database.session_factory() as session:
        role = Role(name="default", display_name="Default", description="demo")
        session.add(role)
        await session.flush()
        session.add(
            User(
                user_id="alice",
                username="alice",
                password_hash="scrypt$test",
                role_id=role.id,
                is_admin=False,
            )
        )
        session.add(
            AuditLog(actor_user_id="alice", action="login", target="self", detail=None)
        )
        await session.commit()

        users = (await session.execute(select(User))).scalars().all()
        assert len(users) == 1
        assert users[0].role_id == role.id

        mode = (await session.execute(text("PRAGMA journal_mode"))).scalar()
        assert str(mode).lower() == "wal"

    await database.dispose()


@pytest.mark.asyncio
async def test_healthz_alive_without_touching_dependencies(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    database = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")

    async def boom() -> None:
        raise AssertionError("healthz must not call docker")

    app = create_app(settings, database=database, docker_ping=boom)
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_readyz_ok_and_fail_paths(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    database = create_database(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")

    async def docker_ok() -> None:
        return None

    app = create_app(settings, database=database, docker_ping=docker_ok)
    transport = ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            ok = await client.get("/readyz")
            assert ok.status_code == 200
            body = ok.json()
            assert body["status"] == "ready"
            assert body["checks"] == {"database": "ok", "docker": "ok"}

    async def docker_down() -> None:
        raise RuntimeError("socket proxy unreachable")

    app2 = create_app(settings, database=database, docker_ping=docker_down)
    transport2 = ASGITransport(app=app2)
    async with app2.router.lifespan_context(app2):
        async with AsyncClient(transport=transport2, base_url="http://test") as client:
            bad = await client.get("/readyz")
            assert bad.status_code == 503
            payload = bad.json()
            assert payload["status"] == "not_ready"
            assert payload["checks"]["database"] == "ok"
            assert payload["checks"]["docker"] == "fail"
