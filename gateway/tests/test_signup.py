"""Identity-number sign-up, administration and protected persistence."""
from __future__ import annotations

import html
import json

import pytest
from sqlalchemy import select

from app.auth.base import id_number_check_digit_ok, normalize_id_number
from app.db.models import AuditLog, User
from tests._identity_fixtures import account_fields, id_number_for
from tests.test_reaper import ADMIN_PASSWORD, ORIGIN, AdminWithoutAccounts, Apps, apps, login, running

NUMBER = "11010519491231002X"  # Published checksum example.
PASSWORD = "employee-password-1"
FIELDS = {
    "id_number": NUMBER, "full_name": "张三", "department": "财务", "phone": "13800138000",
    "password": PASSWORD, "password_confirm": PASSWORD,
}


def test_identity_number_normalization_and_checksum() -> None:
    assert normalize_id_number(" " + NUMBER.lower() + " ") == NUMBER
    assert id_number_check_digit_ok(NUMBER)
    assert normalize_id_number("alice") is None
    assert not id_number_check_digit_ok(NUMBER[:-1] + "1")


async def test_registration_is_closed_until_an_administrator_exists(apps: Apps) -> None:
    async with running(apps(bootstrap_admin_id_number=None, bootstrap_admin_password=None).app) as client:
        assert 'href="/register"' not in (await client.get("/login")).text
        assert (await client.get("/register")).status_code == 403
        assert (await client.post("/register", json=FIELDS, headers=ORIGIN)).status_code == 403


async def test_registration_stays_closed_with_a_provider_that_cannot_create_users(apps: Apps) -> None:
    async with running(apps(auth=AdminWithoutAccounts()).app) as client:
        assert 'href="/register"' not in (await client.get("/login")).text
        assert (await client.get("/register")).status_code == 403
        assert (await client.post("/register", json=FIELDS, headers=ORIGIN)).status_code == 403


async def test_registration_approval_and_login_use_the_random_account_id(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        signed = await client.post("/register", json=FIELDS, headers=ORIGIN)
        assert signed.status_code == 201
        account = signed.json()["user_id"]
        assert len(account) == 32
        assert signed.json()["pending"] is True

        async def sign_in(number: str):
            return await client.post("/login", json={"id_number": number, "password": PASSWORD}, headers=ORIGIN)

        assert (await sign_in(NUMBER)).status_code == 401
        await login(client, "admin", ADMIN_PASSWORD)
        accounts = (await client.get("/api/admin/users")).json()["users"]
        registered = next(row for row in accounts if row["user_id"] == account)
        assert registered["id_number_masked"] == "**************002X"
        assert registered["full_name"] == "张三"
        assert NUMBER not in json.dumps(accounts)
        approved = await client.patch(
            f"/api/admin/users/{account}", json={"is_disabled": False}, headers=ORIGIN
        )
        assert approved.status_code == 200
        assert (await sign_in(NUMBER.lower())).status_code == 200
        result = (await client.get("/api/me")).json()
        assert result["user_id"] == account and NUMBER not in json.dumps(result)
        launching_page = await client.get("/", follow_redirects=False)
        assert launching_page.status_code == 200
        assert "欢迎，张三</h1>" in launching_page.text and NUMBER not in launching_page.text
        launched = await client.post("/api/me/container/launch", headers=ORIGIN)
        assert launched.json()["url"] == f"/u/{account}/"

        async with h.app.state.database.session_factory() as session:
            row = await session.get(User, account)
            audit = (await session.scalars(select(AuditLog))).all()
            assert row is not None and NUMBER.encode() not in row.id_number_encrypted
            assert NUMBER not in row.id_number_lookup
            numbers = h.app.state.auth._numbers
            assert numbers.decrypt(row.id_number_encrypted, account) == NUMBER
            assert numbers.encrypt(NUMBER, account) != row.id_number_encrypted
            assert all(NUMBER not in (entry.target or "") for entry in audit)
        assert not {"user_id", "username"} & set(User.__table__.columns.keys())


@pytest.mark.parametrize("first", ["admin", "register"])
async def test_admin_and_registration_share_the_unique_identity_lookup(apps: Apps, first: str) -> None:
    async with running(apps().app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        paths = {"admin": "/api/admin/users", "register": "/register"}
        payload = dict(FIELDS, role="default")
        assert (await client.post(paths[first], json=payload, headers=ORIGIN)).status_code == 201
        second = "register" if first == "admin" else "admin"
        result = await client.post(paths[second], json={**payload, "id_number": NUMBER.lower()}, headers=ORIGIN)
        assert result.status_code == 409
        assert NUMBER not in result.text


@pytest.mark.parametrize("changes", [
    {"id_number": "alice"}, {"id_number": NUMBER[:-1] + "1"},
    {"password": "short", "password_confirm": "short"}, {"password_confirm": "different"},
    {"phone": "not-a-phone"}, {"full_name": " "}, {"department": " "},
])
async def test_admin_and_registration_reject_the_same_invalid_account_fields(apps: Apps, changes: dict) -> None:
    async with running(apps().app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        payload = {**FIELDS, "role": "default", **changes}
        signup = await client.post("/register", json=payload, headers=ORIGIN)
        admin = await client.post("/api/admin/users", json=payload, headers=ORIGIN)
        assert signup.status_code == admin.status_code == 400
        assert signup.json() == admin.json()
        assert NUMBER not in signup.text and PASSWORD not in signup.text


async def test_form_requires_password_confirmation_and_never_echoes_the_number(apps: Apps) -> None:
    async with running(apps().app) as client:
        fields = {key: value for key, value in FIELDS.items() if key != "password_confirm"}
        refused = await client.post("/register", data=fields, headers=ORIGIN)
        assert refused.status_code == 400 and "两次输入的密码不一致" in refused.text
        assert NUMBER not in refused.text and PASSWORD not in refused.text
        assert 'name="full_name" value="张三"' in refused.text
        ok = await client.post("/register", data=FIELDS, headers=ORIGIN)
        assert ok.status_code == 303 and ok.headers["location"] == "/login?registered=pending"


async def test_registration_failure_escapes_profile_fields(apps: Apps) -> None:
    full_name = '"><script>alert("x")</script>'
    async with running(apps().app) as client:
        response = await client.post(
            "/register", data={**FIELDS, "full_name": full_name, "phone": "123"}, headers=ORIGIN,
        )
        assert response.status_code == 400
        assert html.escape(full_name, quote=True) in response.text
        assert "<script>" not in response.text


async def test_missing_or_invalid_fields_cannot_create_accounts(apps: Apps) -> None:
    async with running(apps().app) as client:
        for body in ([], {"id_number": 123}, {**FIELDS, "phone": []}):
            assert (await client.post("/register", json=body, headers=ORIGIN)).status_code == 400
        cross_site = await client.post("/register", json=FIELDS, headers={"origin": "http://other.test"})
        assert cross_site.status_code == 403


@pytest.mark.parametrize("setting, status", [
    ({"registration_enabled": False}, 403),
    ({"registration_default_role": "nope"}, 503),
    ({"registration_default_role": "broken"}, 503),
])
async def test_registration_switch_and_default_role(apps: Apps, setting: dict, status: int) -> None:
    async with running(apps(**setting).app) as client:
        assert (await client.post("/register", json=FIELDS, headers=ORIGIN)).status_code == status


async def test_admin_created_account_can_login_without_registration_approval(apps: Apps) -> None:
    async with running(apps().app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        added = await client.post("/api/admin/users", json={
            **account_fields("employee"), "password": PASSWORD, "role": "default",
        }, headers=ORIGIN)
        assert added.status_code == 201 and not added.json()["user"]["is_disabled"]
        account_id = added.json()["user"]["user_id"]
        updated = await client.patch(
            f"/api/admin/users/{account_id}", json={"full_name": "新姓名", "phone": ""}, headers=ORIGIN,
        )
        assert updated.status_code == 200
        assert updated.json()["user"]["full_name"] == "新姓名"
        assert updated.json()["user"]["phone"] is None
        await login(client, "employee", PASSWORD)
        assert (await client.get("/api/me")).json()["user_id"] == account_id
