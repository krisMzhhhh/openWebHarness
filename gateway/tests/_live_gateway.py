"""Gateway factory for topology tests that depend on isolated workspace prefixes."""

import os
from contextvars import ContextVar

from app.auth import local_db
from app.main import create_app
from tests._identity_fixtures import id_number_for


def create_test_app():
    bootstrap_alias = os.environ["OWH_TEST_BOOTSTRAP_ALIAS"]
    alias: ContextVar[str | None] = ContextVar("workspace_test_alias", default=None)
    insert = local_db.LocalDBAuth._insert_account
    random_id = local_db._new_account_id

    async def insert_for_test(self, **account):
        name = bootstrap_alias if account["id_number"] == id_number_for(bootstrap_alias) else (
            account["profile"].get("full_name") or ""
        )
        token = alias.set(name if name and account["id_number"] == id_number_for(name) else None)
        try:
            return await insert(self, **account)
        finally:
            alias.reset(token)

    local_db.LocalDBAuth._insert_account = insert_for_test
    local_db._new_account_id = lambda: alias.get() or random_id()
    return create_app()
