"""Idempotent, transactional SQLite schema migrator based on ``PRAGMA user_version``."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import Base

LATEST_SCHEMA_VERSION = 5


class SchemaVersionError(RuntimeError):
    """Raised when an existing SQLite database is newer than this binary supports."""


def _migrate_v1(conn: Connection) -> None:
    """Ensure Phase-1 base tables exist and legacy ``users`` has ``is_disabled``."""
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS roles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name VARCHAR(64) NOT NULL UNIQUE,
                display_name VARCHAR(128) NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_roles_name ON roles (name)"))

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id VARCHAR(59) NOT NULL UNIQUE,
                username VARCHAR(64) NOT NULL,
                password_hash VARCHAR(255) NOT NULL,
                role_id INTEGER NOT NULL REFERENCES roles (id),
                is_admin BOOLEAN NOT NULL DEFAULT 0,
                is_disabled BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_login_at DATETIME NULL,
                CONSTRAINT uq_users_username UNIQUE (username)
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_user_id ON users (user_id)"))

    columns = {
        row[1]
        for row in conn.execute(text("PRAGMA table_info(users)")).fetchall()
    }
    if "is_disabled" not in columns:
        conn.execute(
            text("ALTER TABLE users ADD COLUMN is_disabled BOOLEAN NOT NULL DEFAULT 0")
        )

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_user_id VARCHAR(59) NULL,
                action VARCHAR(64) NOT NULL,
                target VARCHAR(255) NULL,
                detail TEXT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_audit_logs_actor_user_id ON audit_logs (actor_user_id)"
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_logs_action ON audit_logs (action)"))
    conn.execute(
        text("CREATE INDEX IF NOT EXISTS ix_audit_logs_created_at ON audit_logs (created_at)")
    )


def _migrate_v2(conn: Connection) -> None:
    """Create the four Phase-2 tables and indexes without disturbing Phase-1 rows."""
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS container_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id VARCHAR(59) NOT NULL,
                container_name VARCHAR(128) NOT NULL,
                role VARCHAR(64) NULL,
                started_at DATETIME NOT NULL,
                stopped_at DATETIME NULL,
                stop_reason VARCHAR(32) NULL
            )
            """
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_container_runs_user_started "
            "ON container_runs (user_id, started_at)"
        )
    )

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS llm_usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id VARCHAR(59) NOT NULL,
                role VARCHAR(64) NOT NULL,
                source_type VARCHAR(16) NOT NULL,
                model VARCHAR(128) NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                status_code INTEGER NOT NULL DEFAULT 200,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_llm_usage_created_user "
            "ON llm_usage_events (created_at, user_id)"
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_llm_usage_role_created "
            "ON llm_usage_events (role, created_at)"
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_llm_usage_model_created "
            "ON llm_usage_events (model, created_at)"
        )
    )

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS token_quotas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_type VARCHAR(16) NOT NULL,
                scope_key VARCHAR(64) NOT NULL,
                daily_limit_tokens INTEGER NULL,
                monthly_limit_tokens INTEGER NULL,
                updated_by VARCHAR(59) NULL,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_token_quotas_scope UNIQUE (scope_type, scope_key)
            )
            """
        )
    )

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS companion_devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id VARCHAR(59) NOT NULL,
                token_hash VARCHAR(128) NOT NULL,
                device_name VARCHAR(128) NOT NULL DEFAULT '',
                platform VARCHAR(16) NOT NULL,
                last_seen_at DATETIME NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                revoked_at DATETIME NULL
            )
            """
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_companion_devices_user_id "
            "ON companion_devices (user_id)"
        )
    )
    conn.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_companion_devices_active_user "
            "ON companion_devices (user_id) WHERE revoked_at IS NULL"
        )
    )


def _migrate_v3(conn: Connection) -> None:
    """Give ``users`` the three profile columns; an account that predates them keeps NULL."""
    columns = {row[1] for row in conn.execute(text("PRAGMA table_info(users)")).fetchall()}
    for name, decl in (
        ("full_name", "VARCHAR(64)"),
        ("department", "VARCHAR(64)"),
        ("phone", "VARCHAR(32)"),
    ):
        if name not in columns:
            conn.execute(text(f"ALTER TABLE users ADD COLUMN {name} {decl}"))


def _migrate_v4(conn: Connection) -> None:
    """Create the encrypted identity schema on an empty development database."""
    if conn.execute(text("SELECT 1 FROM users LIMIT 1")).first() is not None:
        raise SchemaVersionError("local identity schema changed; reset the development database before starting")
    conn.execute(text("DROP TABLE users"))
    Base.metadata.tables["users"].create(conn)


def _migrate_v5(conn: Connection) -> None:
    """Create ``volume_usage_cache`` for Layer 13a personal volume size caching."""
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS volume_usage_cache (
                user_id VARCHAR(59) PRIMARY KEY NOT NULL,
                volume_name VARCHAR(128) NOT NULL,
                bytes_used INTEGER NULL,
                file_count INTEGER NULL,
                fs_total_bytes INTEGER NULL,
                fs_free_bytes INTEGER NULL,
                scan_ms INTEGER NULL,
                error TEXT NULL,
                scanned_at DATETIME NOT NULL
            )
            """
        )
    )


_MIGRATIONS: tuple[tuple[int, Callable[[Connection], None]], ...] = (
    (1, _migrate_v1),
    (2, _migrate_v2),
    (3, _migrate_v3),
    (4, _migrate_v4),
    (5, _migrate_v5),
)


def _read_user_version(conn: Connection) -> int:
    value = conn.execute(text("PRAGMA user_version")).scalar()
    return int(value or 0)


async def run_migrations(engine: AsyncEngine) -> int:
    """Apply pending SQLite migrations transactionally and return the final schema version."""
    if engine.dialect.name != "sqlite":
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return LATEST_SCHEMA_VERSION

    async with engine.connect() as conn:
        current = await conn.run_sync(_read_user_version)

    if current > LATEST_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"database schema version {current} is newer than supported {LATEST_SCHEMA_VERSION}"
        )

    for target_version, step in _MIGRATIONS:
        if current >= target_version:
            continue
        async with engine.connect() as conn:
            # pysqlite opens a transaction of its own only before DML, so a
            # bare ``engine.begin()`` would let every CREATE TABLE and the
            # version stamp commit on their own; a step failing halfway would
            # stay half-applied. The ``BEGIN`` is issued here instead, on this
            # one connection, and covers both.
            await conn.exec_driver_sql("BEGIN")
            try:
                await conn.run_sync(step)
                await conn.exec_driver_sql(f"PRAGMA user_version = {int(target_version)}")
            except BaseException:
                await conn.rollback()
                raise
            await conn.commit()
        current = target_version

    return current
