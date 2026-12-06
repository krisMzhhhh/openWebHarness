"""Fixtures shared by every layer's tests.

One rule lives here: a test that builds a ``Database`` disposes it before it ends.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from sqlalchemy import event

from app.config import Settings
from app.db import database as database_module
from app.db.database import Database

# Tests must not depend on a developer's gateway/.env (PUBLIC_ORIGIN,
# BOOTSTRAP_ADMIN_*, ...), which Settings would otherwise pick up silently from
# the working directory. No env file for the whole run; a test that wants one
# passes ``_env_file=...`` explicitly.
Settings.model_config["env_file"] = None

# The background Reaper lists containers the moment an app starts. Tests drive
# it explicitly (tests/test_reaper.py); every other test gets an app whose
# lifespan leaves the loop off, so no unit test ever touches a real engine.
os.environ.setdefault("REAPER_ENABLED", "false")

# Databases built by tests (or by an app lifespan) whose engine is still undisposed.
_live: list[Database] = []
_create_database = database_module.create_database


def _forget(built: Database) -> Callable[[object], None]:
    def on_disposed(engine: object) -> None:
        _live[:] = [database for database in _live if database is not built]

    return on_disposed


def _tracked_create_database(database_url: str, *, echo: bool = False) -> Database:
    """``create_database`` that keeps hold of what it built until the engine is disposed."""
    database = _create_database(database_url, echo=echo)
    _live.append(database)
    event.listen(database.engine.sync_engine, "engine_disposed", _forget(database))
    return database


# The test modules bind ``create_database`` by name when pytest imports them, which is
# after this file, so every database a test builds goes through the tracked one.
database_module.create_database = _tracked_create_database


@pytest.fixture(autouse=True)
async def _databases_are_disposed() -> AsyncIterator[None]:
    """Fail the test that leaks a database, not whichever later test the collector picks.

    An undisposed engine keeps its aiosqlite connections, and with them their threads,
    until the garbage collector happens upon them; that surfaces only as a
    ``ResourceWarning`` against some unrelated test.
    """
    yield
    leaked = list(_live)
    for database in leaked:
        await database.dispose()
    assert not leaked, (
        f"{len(leaked)} Database left for the fixture to dispose: "
        + ", ".join(str(database.engine.url) for database in leaked)
        + ". Call `await database.dispose()` before the test ends, or take the `database` fixture."
    )


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    """A temporary database for one test, disposed when the test ends."""
    db = _tracked_create_database(f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}")
    yield db
    await db.dispose()
