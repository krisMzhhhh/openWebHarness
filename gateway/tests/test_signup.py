"""Self-service sign-up at /register: what it accepts, what it refuses, and the account it makes.

An account created here logs in with an ID number. That number is a login name and
nothing else: the account's ``user_id`` — the code that travels in workspace URLs,
container names and access logs — is derived from it and does not contain it.
"""

from __future__ import annotations

import html
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.auth.base import (
    PROFILE_LIMITS,
    UserIdentity,
    UsernameTakenError,
    id_number_check_digit_ok,
    normalize_id_number,
    sanitize_user_id,
)
from app.auth.local_db import LocalDBAuth
from app.db.database import Database
from app.db.models import User
from tests.test_reaper import (
    ADMIN_PASSWORD,
    AdminWithoutAccounts,
    Apps,
    ORIGIN,
    apps,
    login,
    patch,
    running,
    settings,
)

# The sample number of GB 11643-1999, and one more that passes the same rule.
ID_NUMBER = "11010519491231002X"
OTHER_ID_NUMBER = "110101199003070011"
CODE = sanitize_user_id(ID_NUMBER, opaque=True)
PHONE = "13800138000"
PASSWORD = "zhang-san-secret-1"
SIGNUP = {
    "id_number": ID_NUMBER,
    "full_name": "张三",
    "department": "财务部",
    "phone": PHONE,
    "password": PASSWORD,
    "password_confirm": PASSWORD,
}
CLOSED_MESSAGE = "管理员暂未开放自助注册"


def form(**changes: str) -> dict[str, str]:
    return {**SIGNUP, **changes}


def as_json_body(fields: dict[str, str]) -> dict[str, str]:
    """The same sign-up as a JSON caller sends it: no second password."""
    return {name: value for name, value in fields.items() if name != "password_confirm"}


async def sign_up(client: AsyncClient, **changes: str) -> httpx.Response:
    return await client.post("/register", data=form(**changes), headers=ORIGIN)


async def accounts(client: AsyncClient) -> dict[str, dict]:
    """The account list by login name, read as the administrator."""
    await login(client, "admin", ADMIN_PASSWORD)
    listed = (await client.get("/api/admin/users")).json()["users"]
    return {user["username"]: user for user in listed}


# --- the ID number and the code it becomes ------------------------------------------


def test_an_id_number_is_recognised_by_its_shape() -> None:
    assert normalize_id_number(" 11010519491231002x ") == ID_NUMBER
    for not_an_id in ("admin", "", "11010519491231002", "A1010519491231002X", "11010519491231002XA"):
        assert normalize_id_number(not_an_id) is None, not_an_id


def test_the_check_character_catches_a_typo() -> None:
    assert id_number_check_digit_ok(ID_NUMBER)
    assert id_number_check_digit_ok(OTHER_ID_NUMBER)
    for typo in (ID_NUMBER[:-1] + "0", ID_NUMBER[:-1] + "1", "11015019491231002X"):
        assert not id_number_check_digit_ok(typo), typo


def test_an_id_number_label_is_a_stable_code_that_is_not_the_number() -> None:
    label = sanitize_user_id(ID_NUMBER, opaque=True)
    assert label.startswith("u-") and len(label) == 14
    assert label == sanitize_user_id(ID_NUMBER, opaque=True)
    assert label != ID_NUMBER and ID_NUMBER not in label
    # Two people, two codes.
    assert sanitize_user_id(OTHER_ID_NUMBER, opaque=True) != label
    # A login name that is not an ID number keeps its readable label.
    assert sanitize_user_id("alice") == "alice"


def test_an_identity_is_called_by_its_name_when_it_has_one() -> None:
    assert UserIdentity("u-1", ID_NUMBER, "default", False, "张三").display_name == "张三"
    assert UserIdentity("admin", "admin", "default", True).display_name == "admin"


# --- sign-up through the form -------------------------------------------------------


async def test_sign_up_makes_an_account_with_a_profile_under_a_code(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        # The login page offers the way in.
        page = await client.get("/login")
        assert 'href="/register"' in page.text
        assert "用户名 / 身份证号" in page.text

        # Spaces around a value are not part of it; the check character may be typed small.
        response = await sign_up(
            client, id_number=f" {ID_NUMBER[:-1]}x ", full_name=" 张三 ", department=" 财务部 "
        )
        assert (response.status_code, response.headers["location"]) == (303, "/login?registered=1")
        # Registering does not also sign in.
        assert "set-cookie" not in response.headers
        assert (await client.get("/api/me")).status_code == 401

        after = await client.get("/login?registered=1")
        assert "注册成功，请用身份证号登录。" in after.text
        # The notice is a constant: nothing the visitor typed comes back on the page.
        for typed in (ID_NUMBER, "张三", PHONE, PASSWORD):
            assert typed not in after.text

        user = (await accounts(client))[ID_NUMBER]
        assert (user["full_name"], user["department"], user["phone"]) == ("张三", "财务部", PHONE)
        assert (user["role"], user["is_admin"], user["is_disabled"]) == ("default", False, False)
        assert user["last_login_at"] is None
        # The code is what workspace URLs and container names carry from here on.
        assert user["user_id"] == CODE

        (row,) = [
            entry for entry in await h.app.state.audit.recent(limit=200) if entry.action == "auth.register"
        ]
        assert (row.actor_user_id, row.target) == (CODE, ID_NUMBER)

        # A working account, found the same way however the check character was typed.
        typed_small = await client.post(
            "/login",
            json={"username": ID_NUMBER[:-1] + "x", "password": PASSWORD},
            headers=ORIGIN,
        )
        assert typed_small.status_code == 200
        me = (await client.get("/api/me")).json()
        assert (me["user_id"], me["username"], me["role"]) == (CODE, ID_NUMBER, "default")


async def test_sign_up_answers_a_json_caller_with_the_new_account(apps: Apps) -> None:
    async with running(apps().app) as client:
        response = await client.post("/register", json=as_json_body(SIGNUP), headers=ORIGIN)
        assert response.status_code == 201
        assert response.json() == {"user_id": CODE, "pending": False}
        assert (await accounts(client))[ID_NUMBER]["phone"] == PHONE


async def test_a_second_sign_up_with_the_same_id_number_is_refused(apps: Apps) -> None:
    async with running(apps().app) as client:
        assert (await sign_up(client)).status_code == 303

        again = await sign_up(client, full_name="李四")
        assert again.status_code == 409
        assert "该身份证号已注册" in again.text
        # The refusal page keeps the form; the account behind the number is unchanged.
        assert 'name="full_name" value="李四"' in again.text

        as_json = await client.post("/register", json=as_json_body(form(full_name="李四")), headers=ORIGIN)
        assert as_json.status_code == 409
        assert "该身份证号已注册" in as_json.json()["detail"]
        # Still one account, with the first name. (Newest first: it was created after admin.)
        assert [(name, user["full_name"]) for name, user in (await accounts(client)).items()] == [
            (ID_NUMBER, "张三"),
            ("admin", None),
        ]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"id_number": "12345"}, "身份证号应为 18 位"),
        ({"id_number": ID_NUMBER[:-1] + "1"}, "身份证号不正确"),
        ({"full_name": "  "}, "请填写姓名"),
        ({"department": ""}, "请填写部门"),
        ({"phone": "23800138000"}, "手机号应为 1 开头的 11 位数字"),
        ({"phone": "1380013800a"}, "手机号应为 1 开头的 11 位数字"),
        ({"password": "short", "password_confirm": "short"}, "密码至少 8 位"),
        ({"password": "x" * 1025, "password_confirm": "x" * 1025}, "密码至少 8 位"),
        ({"password_confirm": "another-secret-1"}, "两次输入的密码不一致"),
    ],
)
async def test_sign_up_refuses_a_bad_form_and_makes_no_account(
    apps: Apps, changes: dict[str, str], message: str
) -> None:
    async with running(apps().app) as client:
        response = await sign_up(client, **changes)
        assert response.status_code == 400, changes
        assert message in response.text
        # The form comes back as it was filled in, except for the passwords.
        expected = form(**changes)
        for name, value in expected.items():
            if name in ("password", "password_confirm"):
                assert value not in response.text, changes
            else:
                assert f'name="{name}" value="{value}"' in response.text, (name, changes)
        assert list(await accounts(client)) == ["admin"]


async def test_a_form_needs_password_confirmation_but_json_may_omit_it(apps: Apps) -> None:
    async with running(apps().app) as client:
        fields = as_json_body(SIGNUP)
        refused = await client.post("/register", data=fields, headers=ORIGIN)
        assert refused.status_code == 400
        assert "两次输入的密码不一致" in refused.text
        assert PASSWORD not in refused.text

        invalid = await client.post(
            "/register", json={**fields, "password_confirm": 1}, headers=ORIGIN
        )
        assert invalid.status_code == 400
        assert (await client.post("/register", json=fields, headers=ORIGIN)).status_code == 201


async def test_sign_up_puts_a_refused_form_back_escaped(apps: Apps) -> None:
    hostile = '"><script>alert("x")</script>'
    async with running(apps().app) as client:
        response = await sign_up(client, full_name=hostile, department="<b>&amp;", phone="123")
        assert response.status_code == 400
        assert "手机号应为 1 开头的 11 位数字" in response.text
        # The browser shows what was typed; none of it is parsed as markup.
        assert f'name="full_name" value="{html.escape(hostile, quote=True)}"' in response.text
        assert f'name="department" value="{html.escape("<b>&amp;", quote=True)}"' in response.text
        assert "<script>" not in response.text and "<b>" not in response.text
        assert list(await accounts(client)) == ["admin"]


async def test_sign_up_refuses_bodies_it_cannot_read(apps: Apps) -> None:
    async with running(apps().app) as client:
        bodies = [
            [],
            "string",
            {**SIGNUP, "phone": 13800138000},
            {name: value for name, value in SIGNUP.items() if name != "department"},
        ]
        for body in bodies:
            response = await client.post("/register", json=body, headers=ORIGIN)
            assert (response.status_code, response.json()) == (400, {"detail": "invalid request"}), body
        oversized = await client.post(
            "/register", content="x" * 9000, headers={**ORIGIN, "content-type": "application/json"}
        )
        assert oversized.status_code == 400
        # Bytes without a JSON content type are read as a form, and hold none of the fields.
        garbage = await client.post("/register", content=b"\xff\xfe\x00", headers=ORIGIN)
        assert garbage.status_code == 400
        assert list(await accounts(client)) == ["admin"]


async def test_a_cross_site_sign_up_never_reaches_the_handler(apps: Apps) -> None:
    async with running(apps().app) as client:
        response = await client.post(
            "/register", data=form(), headers={"origin": "https://evil.example"}
        )
        assert response.status_code == 403
        assert list(await accounts(client)) == ["admin"]


# --- the switches -------------------------------------------------------------------


async def test_sign_up_can_be_closed(apps: Apps) -> None:
    async with running(apps(registration_enabled=False).app) as client:
        # Nothing advertises it, and a stale bookmark is told it is closed.
        assert 'href="/register"' not in (await client.get("/login")).text
        page = await client.get("/register")
        assert page.status_code == 403
        assert CLOSED_MESSAGE in page.text
        # The page is there to say so; its form is not on offer. The message has to be
        # outside the form, or hiding the form would leave a blank page.
        assert 'action="/register" hidden>' in page.text
        assert page.text.index(CLOSED_MESSAGE) < page.text.index("<form")
        assert 'href="/login"' in page.text
        refused = await sign_up(client)
        assert refused.status_code == 403
        as_json = await client.post("/register", json=as_json_body(SIGNUP), headers=ORIGIN)
        assert (as_json.status_code, CLOSED_MESSAGE in as_json.json()["detail"]) == (403, True)
        assert list(await accounts(client)) == ["admin"]


async def test_sign_up_needs_a_provider_that_creates_accounts(apps: Apps) -> None:
    async with running(apps(auth=AdminWithoutAccounts()).app) as client:
        assert 'href="/register"' not in (await client.get("/login")).text
        assert (await client.get("/register")).status_code == 403
        assert (await sign_up(client)).status_code == 403


@pytest.mark.parametrize("role", ["nope", "broken"])
async def test_sign_up_stays_closed_while_its_role_is_not_a_loadable_preset(
    apps: Apps, role: str
) -> None:
    # An account with such a role could never launch: better no account than a broken one.
    async with running(apps(registration_default_role=role).app) as client:
        response = await sign_up(client)
        assert response.status_code == 503
        assert "注册暂不可用" in response.text
        assert list(await accounts(client)) == ["admin"]


async def test_sign_up_waits_for_an_administrator_when_approval_is_on(apps: Apps) -> None:
    async with running(apps(registration_requires_approval=True).app) as client:
        response = await sign_up(client)
        location = response.headers["location"]
        assert (response.status_code, location) == (303, "/login?registered=pending")
        assert "管理员审核通过后才能登录" in (await client.get(location)).text

        # Registered, but not yet a principal.
        refused = await client.post(
            "/login", json={"username": ID_NUMBER, "password": PASSWORD}, headers=ORIGIN
        )
        assert refused.status_code == 401
        user = (await accounts(client))[ID_NUMBER]
        assert user["is_disabled"] is True

        # The console's own switch is the approval.
        approved = await patch(client, user["user_id"], {"is_disabled": False})
        assert (approved.status_code, approved.json()["user"]["is_disabled"]) == (200, False)
        await client.post("/logout", headers=ORIGIN)
        await login(client, ID_NUMBER, PASSWORD)


async def test_a_pending_sign_up_is_reported_as_pending_to_a_json_caller(apps: Apps) -> None:
    async with running(apps(registration_requires_approval=True).app) as client:
        response = await client.post("/register", json=as_json_body(SIGNUP), headers=ORIGIN)
        assert response.status_code == 201
        assert response.json() == {"user_id": CODE, "pending": True}


async def test_the_pages_call_a_person_by_name_never_by_id_number(apps: Apps) -> None:
    async with running(apps().app) as client:
        assert (await sign_up(client)).status_code == 303
        await login(client, ID_NUMBER, PASSWORD)
        # The workspace is not running: this is the page that waits for "enter".
        page = await client.get("/", follow_redirects=False)
        assert page.status_code == 200
        assert "欢迎，张三</h1>" in page.text
        # Not in the greeting, and not in the address the page will go to.
        assert ID_NUMBER not in page.text
        assert f"/u/{CODE}/" in page.text


# --- the administrator's side of the profile ----------------------------------------


async def test_an_administrator_gives_an_account_a_profile_and_changes_it(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        created = await client.post(
            "/api/admin/users",
            json={
                "username": "wangwu",
                "password": "wang-wu-secret-1",
                "role": "default",
                "full_name": " 王五 ",
                "department": "研发部",
                "phone": PHONE,
            },
            headers=ORIGIN,
        )
        assert created.status_code == 201
        user = created.json()["user"]
        assert (user["full_name"], user["department"], user["phone"]) == ("王五", "研发部", PHONE)
        # The reply is the stored row, timestamps included.
        assert user == (await accounts(client))["wangwu"]

        changed = await patch(client, user["user_id"], {"full_name": "王老五", "phone": ""})
        assert changed.status_code == 200
        assert (changed.json()["user"]["full_name"], changed.json()["user"]["phone"]) == ("王老五", None)
        assert changed.json()["user"]["department"] == "研发部"
        # The audit names the fields; the values stay out of it.
        (row,) = [
            entry
            for entry in await h.app.state.audit.recent(limit=200)
            if entry.action == "admin.user_update"
        ]
        assert row.detail == "fields=full_name,phone"

        for bad in (
            {"full_name": "名" * (PROFILE_LIMITS["full_name"] + 1)},
            {"department": "部" * (PROFILE_LIMITS["department"] + 1)},
            {"phone": "1" * (PROFILE_LIMITS["phone"] + 1)},
            {"full_name": 42},
            {"full_name": None},
        ):
            refused = await patch(client, user["user_id"], bad)
            assert refused.status_code == 400, bad
        refused = await client.post(
            "/api/admin/users",
            json={"username": "zhaoliu", "password": "zhao-liu-secret", "role": "default", "full_name": []},
            headers=ORIGIN,
        )
        assert refused.status_code == 400
        # A refused change changes nothing.
        stored = (await accounts(client))["wangwu"]
        assert (stored["full_name"], stored["phone"]) == ("王老五", None)
        assert "zhaoliu" not in await accounts(client)


async def test_an_id_number_typed_by_an_administrator_gets_the_same_code(
    tmp_path: Path, database: Database
) -> None:
    """The rule is about the login name, whoever entered it: the number never reaches a URL."""
    await database.create_all()
    auth = LocalDBAuth(database, settings(tmp_path))
    identity = await auth.create_user(username=ID_NUMBER.lower(), password=PASSWORD, role="default")
    assert identity.user_id == CODE
    assert identity.username == ID_NUMBER
    assert (await auth.authenticate(ID_NUMBER.lower(), PASSWORD)) == identity
    assert (await auth.authenticate(ID_NUMBER, PASSWORD)) == identity
    async with database.session_factory() as session:
        stored = (await session.execute(select(User).where(User.username == ID_NUMBER))).scalar_one()
        assert stored.user_id == CODE


async def test_a_legacy_lowercase_id_can_sign_in_and_blocks_duplicate_creation(
    tmp_path: Path, database: Database
) -> None:
    await database.create_all()
    auth = LocalDBAuth(database, settings(tmp_path))
    created = await auth.create_user(username=ID_NUMBER, password=PASSWORD, role="default")
    async with database.session_factory() as session:
        stored = (await session.scalars(select(User).where(User.user_id == created.user_id))).one()
        stored.username = ID_NUMBER.lower()
        await session.commit()

    expected = UserIdentity(created.user_id, ID_NUMBER.lower(), created.role, created.is_admin)
    assert await auth.authenticate(ID_NUMBER, PASSWORD) == expected
    assert await auth.authenticate(ID_NUMBER.lower(), PASSWORD) == expected
    with pytest.raises(UsernameTakenError):
        await auth.create_user(username=ID_NUMBER, password=PASSWORD, role="default")

    # A database created before normalization can already have both spellings.
    async with database.session_factory() as session:
        legacy = (await session.scalars(select(User).where(User.user_id == created.user_id))).one()
        session.add(
            User(
                user_id="legacy-second",
                username=ID_NUMBER,
                password_hash=legacy.password_hash,
                role_id=legacy.role_id,
            )
        )
        await session.commit()
    assert await auth.authenticate(ID_NUMBER.lower(), PASSWORD) == expected
    uppercase_account = await auth.authenticate(ID_NUMBER, PASSWORD)
    assert uppercase_account is not None and uppercase_account.user_id == "legacy-second"
