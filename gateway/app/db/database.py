"""Async engine / session factory with SQLite WAL pragmas."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.db.migrations import run_migrations
from app.db.models import Base


def _enable_sqlite_wal(dbapi_conn, connection_record) -> None:  # noqa: ARG001
    """Turn on WAL + durable sync for SQLite connections."""
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@dataclass
class Database:
    """Thin holder so later layers can swap engines without touching routes."""

    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]

    async def migrate(self) -> int:
        return await run_migrations(self.engine)

    async def create_all(self) -> None:
        await self.migrate()

    async def dispose(self) -> None:
        await self.engine.dispose()

    async def ping(self) -> None:
        async with self.session_factory() as session:
            await session.execute(text("SELECT 1"))


def as_utc(value: datetime | None) -> datetime | None:
    """Read a ``DateTime(timezone=True)`` column as aware UTC.

    SQLite has no zone: ``CURRENT_TIMESTAMP`` and anything bound from Python
    are stored as bare UTC wall-clock text and come back naive.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_naive_utc(value: datetime) -> datetime:
    """Normalize a datetime to naive UTC wall-clock for SQLite storage/queries."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def create_database(database_url: str, *, echo: bool = False) -> Database:
    """Build engine + sessionmaker; attach WAL pragmas for SQLite URLs."""
    connect_args: dict = {}
    if database_url.startswith("sqlite"):
        # Needed when the same file is touched from threads / multiple tasks.
        connect_args["check_same_thread"] = False

    engine = create_async_engine(
        database_url,
        echo=echo,
        connect_args=connect_args,
    )
    if database_url.startswith("sqlite"):
        event.listen(engine.sync_engine, "connect", _enable_sqlite_wal)

    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return Database(engine=engine, session_factory=factory)


# Process-level handle installed by FastAPI lifespan.
_db: Database | None = None


def init_db(database: Database) -> None:
    global _db
    _db = database


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _db is None:
        raise RuntimeError("Database is not initialized")
    return _db.session_factory


def get_database() -> Database:
    if _db is None:
        raise RuntimeError("Database is not initialized")
    return _db


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a request-scoped async session."""
    factory = get_session_factory()
    async with factory() as session:
        yield session
