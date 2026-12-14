"""Layer 12a: the pages, the static files they load, and the API changes the admin console leans on.

The page behaviour is checked through the app (what the browser would get).
What the browser then does with it — tabs, dialogs, the launching animation —
is plain script and is not executed here; the tests pin what it depends on.
"""

from __future__ import annotations

import html
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests._identity_fixtures import id_number_for
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.audit import AuditStore
from app.db.database import Database
from app.llm_proxy import LlmProxyService, LlmUsageStore, UsageRecord
from app.main import create_app
from app.presets.manager import PresetManager
from app.routes.admin import companion_online
from app.routes.pages import script_json
from app.runtime.base import InMemoryStateStore
from tests.test_reaper import (
    ADMIN_PASSWORD,
    BOB_PASSWORD,
    Apps,
    Clock,
    FakeRuntime,
    ORIGIN,
    apps,
    create,
    login,
    running,
    settings,
    two_role_presets,
)

pytestmark = pytest.mark.usefixtures("named_test_accounts")

GATEWAY_DIR = Path(__file__).resolve().parents[1]
APP_DIR = GATEWAY_DIR / "app"
STATIC_DIR = APP_DIR / "static"
TEMPLATES_DIR = APP_DIR / "templates"
ASSET = re.compile(r'(?:href|src)="(/static/[^"]+)"')
HTML_SINKS = ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write", "eval(")

# ``import app.main`` with every file open recorded: a template read here would
# be a read at import, which is what the pages must not do.
_IMPORT_PROBE = """\
import json, sys
from pathlib import Path
opened = []
real_open = Path.open
def spy(self, *args, **kwargs):
    opened.append(self.name)
    return real_open(self, *args, **kwargs)
Path.open = spy
sys.path.insert(0, sys.argv[1])
import app.main
print(json.dumps([name for name in opened if name.endswith(".html")]))
"""


# --- the pages and what they load -------------------------------------------------


def test_every_page_loads_only_static_files_that_exist() -> None:
    pages = sorted(TEMPLATES_DIR.glob("*.html"))
    assert [page.name for page in pages] == [
        "admin.html",
        "error.html",
        "launching.html",
        "login.html",
        "register.html",
    ]
    for page in pages:
        text = page.read_text(encoding="utf-8")
        assets = ASSET.findall(text)
        assert assets, f"{page.name} loads nothing from /static"
        for asset in assets:
            assert (APP_DIR / asset.lstrip("/")).is_file(), f"{page.name} -> {asset}"
        # Every page names its tab: the browser only asks for the icon because of this link.
        assert "/static/favicon.svg" in assets, page.name
        # Nothing from another host: the pages have to work with the network cut off.
        assert not re.search(r'(?:href|src)="(?:https?:)?//', text), page.name
        for sink in HTML_SINKS:
            assert sink not in text, f"{page.name}: {sink}"


def test_the_scripts_import_each_other_and_never_parse_text_as_html() -> None:
    scripts = sorted(STATIC_DIR.glob("*.js"))
    assert [script.name for script in scripts] == [
        "admin.js",
        "admin_presets.js",
        "markdown.js",
        "portal.js",
        "shared.js",
    ]
    for script in scripts:
        text = script.read_text(encoding="utf-8")
        for target in re.findall(r'from\s+"(\./[^"]+)"', text):
            assert (script.parent / target).is_file(), f"{script.name} -> {target}"
        for sink in HTML_SINKS:
            assert sink not in text, f"{script.name}: {sink}"


def test_the_wheel_ships_every_page_file() -> None:
    """The image installs the gateway as a package: a page file outside the wheel is a 404 in production only.

    Hatch picks up non-Python files under ``packages`` by itself; the templates
    are named once more in ``force-include``. A directory listed there as well
    is added twice and the build fails.
    """
    config = tomllib.loads((GATEWAY_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    forced = config["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    for page in TEMPLATES_DIR.glob("*.html"):
        assert forced.get(f"app/templates/{page.name}") == f"app/templates/{page.name}"
    assert not [source for source in forced if (GATEWAY_DIR / source).is_dir()]


def test_page_templates_are_read_when_a_page_is_served_not_at_import() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE, str(GATEWAY_DIR)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-1500:]
    assert json.loads(result.stdout) == []


def test_boot_json_cannot_close_its_script_element() -> None:
    hostile = '</script><script>alert("x")</script>&amp;'
    text = script_json({"url": hostile})
    assert not set("<>&") & set(text)
    assert json.loads(text) == {"url": hostile}


async def test_pages_arrive_filled_in(apps: Apps) -> None:
    async with running(apps().app) as client:
        page = await client.get("/login")
        assert page.status_code == 200
        assert "/static/owh.css" in page.text
        assert "<!--" not in page.text  # every placeholder replaced

        await login(client, "admin", ADMIN_PASSWORD)
        launching = await client.get("/", follow_redirects=False)
        assert launching.status_code == 200
        assert 'src="/static/portal.js"' in launching.text
        assert "<!--" not in launching.text

        assert (await create(client, "bob", password=BOB_PASSWORD)).status_code == 201
        await client.post("/logout", headers=ORIGIN)
        await login(client, "bob", BOB_PASSWORD)
        denied = await client.get("/admin", headers={"accept": "text/html"})
        assert denied.status_code == 403
        assert "/static/owh.css" in denied.text
        assert "<!--" not in denied.text


async def test_static_files_are_served_revalidated_and_never_listed(apps: Apps) -> None:
    async with running(apps().app) as client:
        stylesheet = await client.get("/static/owh.css")
        assert stylesheet.status_code == 200
        assert stylesheet.headers["content-type"].startswith("text/css")
        # Revalidate on every load, so an update cannot leave a browser on yesterday's script.
        assert stylesheet.headers["cache-control"] == "no-cache"
        script = await client.get("/static/admin.js")
        assert script.status_code == 200
        assert "javascript" in script.headers["content-type"]
        assert script.headers["cache-control"] == "no-cache"
        assert (await client.get("/static/missing.js")).status_code == 404
        assert (await client.get("/static/")).status_code == 404
        assert (await client.get("/static/%2e%2e/pyproject.toml")).status_code == 404
        assert (await client.get("/static/../pyproject.toml")).status_code == 404


@pytest.mark.parametrize("url", ["ftp://files.example/companion/", "files.example/companion/", "https://"])
def test_the_companion_download_url_must_be_an_http_url(tmp_path: Path, url: str) -> None:
    with pytest.raises(ValidationError):
        settings(tmp_path, companion_download_url=url)


def test_a_blank_companion_download_url_means_unset(tmp_path: Path) -> None:
    assert settings(tmp_path, companion_download_url="  ").companion_download_url is None


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (None, None),  # unset: the page tells the employee to ask the administrator
        ("https://files.example/companion/", "https://files.example/companion/"),
    ],
)
async def test_the_launching_page_tells_its_script_where_to_get_the_companion(
    tmp_path: Path, apps: Apps, configured: str | None, expected: str | None
) -> None:
    async with running(apps(companion_download_url=configured).app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        page = await client.get("/", follow_redirects=False)
        assert page.status_code == 200
        boot = json.loads(page.text.split('id="boot">')[1].split("</script>")[0])
        assert boot == {
            "targetUrl": "/u/admin/",
            "companionDownloadUrl": expected,
            "brandName": "OpenWebHarness",
        }
        # The script names the page after the deployment; it takes the name from nowhere else.
        assert "boot.brandName" in (STATIC_DIR / "portal.js").read_text(encoding="utf-8")
        assert "OpenWebHarness" not in (STATIC_DIR / "portal.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("external", [None, "https://files.example/companion/"])
async def test_only_signed_in_users_can_download_published_packages(apps: Apps, external: str | None) -> None:
    app = apps(companion_download_url=external).app
    folder = app.state.settings.data_dir / "downloads"
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / "companion-windows.zip"
    archive.write_bytes(b"PK-test")
    (folder / "companion-other.zip").write_bytes(b"unpublished")
    endpoint = "/api/me/companion/download/"
    async with running(app) as client:
        assert (await client.get(endpoint + "windows")).status_code == 401
        await login(client, "admin", ADMIN_PASSWORD)
        page = await client.get("/companion")
        boot = json.loads(page.text.split('id="boot">')[1].split("</script>")[0])
        assert boot.get("companionPlatforms") == (None if external else ["windows"])
        for name in ("linux", "other", "windows.zip"):
            assert (await client.get(endpoint + name)).status_code == 404
        response = await client.get(endpoint + "windows")
        if external:
            assert response.status_code == 404
        else:
            assert response.content == archive.read_bytes()
            assert response.headers["content-type"] == "application/zip"
            assert "companion-windows.zip" in response.headers["content-disposition"]
            assert "no-store" in response.headers["cache-control"]
            archive.unlink()
            assert (await client.get(endpoint + "windows")).status_code == 404


# A deployment's name with everything HTML could read into it.
BRAND = 'Acme <Studio> & "Co"'
SHOWN = html.escape(BRAND, quote=True)


def _shows_the_name_everywhere(pages: dict[str, httpx.Response], wanted: dict[str, int]) -> None:
    """Each page answered as meant, and carries the name whole: in its tab title, escaped, with
    no placeholder left behind."""
    assert {name: page.status_code for name, page in pages.items()} == wanted
    for name, page in pages.items():
        title = page.text.split("<title>", 1)[1].split("</title>", 1)[0]
        assert SHOWN in title, name
        assert SHOWN in page.text and "<Studio>" not in page.text, name
        assert "<!--" not in page.text, name


async def test_every_page_shows_the_deployments_name(
    apps: Apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``BRAND_NAME`` reaches every page a visitor or an administrator can be shown.

    Each page is built in its own module, so the test walks all of them, the refused
    and the failed ones included: a page left out would show a placeholder or the
    built-in name instead of the deployment's.
    """
    pages: dict[str, httpx.Response] = {}
    h = apps(brand_name=BRAND)
    async with running(h.app) as client:
        pages["sign-in"] = await client.get("/login")
        pages["sign-in refused"] = await client.post(
            "/login", data={"id_number": "11010519491231002X", "password": "wrong"}, headers=ORIGIN
        )
        pages["sign-up"] = await client.get("/register")
        pages["sign-up refused"] = await client.post(
            "/register",
            data={
                "id_number": "11010519491231002X",
                "full_name": "张三",
                "department": "财务",
                "phone": "13800138000",
                "password": "employee-password-1",
                "password_confirm": "different",
            },
            headers=ORIGIN,
        )
        await login(client, "admin", ADMIN_PASSWORD)
        pages["console"] = await client.get("/admin", headers={"accept": "text/html"})
        pages["launching"] = await client.get("/", follow_redirects=False)
        pages["no such workspace"] = await client.get("/u/bad_name", headers={"accept": "text/html"})
        assert (await create(client, "bob", password=BOB_PASSWORD)).status_code == 201
        await client.post("/logout", headers=ORIGIN)
        await login(client, "bob", BOB_PASSWORD)
        pages["console refused"] = await client.get("/admin", headers={"accept": "text/html"})

        async def explode(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("a request that fails on its own")

        # The page for an unhandled error. This client takes the 500 the app answers;
        # the one from ``running`` would raise the error instead.
        monkeypatch.setattr(h.runtime, "get_ready_endpoint", explode)
        async with AsyncClient(
            transport=ASGITransport(app=h.app, raise_app_exceptions=False), base_url="http://testserver"
        ) as crashing:
            await login(crashing, "admin", ADMIN_PASSWORD)
            pages["server error"] = await crashing.get("/", headers={"accept": "text/html"})
        # The API docs page is titled after the deployment too.
        assert h.app.title == f"{BRAND} Gateway"

    _shows_the_name_everywhere(
        pages,
        {
            "sign-in": 200,
            "sign-in refused": 401,
            "sign-up": 200,
            "sign-up refused": 400,
            "console": 200,
            "launching": 200,
            "no such workspace": 404,
            "console refused": 403,
            "server error": 500,
        },
    )
    boot = json.loads(pages["launching"].text.split('id="boot">')[1].split("</script>")[0])
    assert boot["brandName"] == BRAND


async def test_the_closed_sign_up_page_shows_the_deployments_name(apps: Apps) -> None:
    pages = {}
    async with running(apps(brand_name=BRAND, registration_enabled=False).app) as client:
        pages["sign-up closed"] = await client.get("/register")
    _shows_the_name_everywhere(pages, {"sign-up closed": 403})


def test_the_launching_page_waits_for_a_click_before_it_starts_anything() -> None:
    """DSH registers the companion's tools only when the companion is online as the workspace
    starts (PIT-031), so arriving at this page must not start the workspace: the employee
    starts it, with the companion beside the button."""
    page = (TEMPLATES_DIR / "launching.html").read_text(encoding="utf-8")
    script = (STATIC_DIR / "portal.js").read_text(encoding="utf-8")
    assert 'id="enter-btn"' in page and 'id="companion-panel"' in page
    # Nothing runs a launch while the page loads: only the two buttons do.
    assert re.search(r"^launch\(\);$", script, re.M) is None
    assert 'retryBtn.addEventListener("click", launch);' in script
    enter = script.split('enterBtn.addEventListener("click"')[1]
    assert "launch();" in enter and "confirm(" in enter
    # The card follows the companion while the page waits.
    assert "watchCompanion();" in script


# --- the console page and the old address -------------------------------------------


async def test_admin_logout_returns_to_login_and_revokes_session(apps: Apps) -> None:
    async with running(apps().app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        headers = {**ORIGIN, "accept": "text/html,application/xhtml+xml"}
        page = await client.get("/admin", headers=headers)
        assert 'method="post" action="/logout"' in page.text
        cookie = page.request.headers["cookie"]
        logout = await client.post("/logout", headers=headers, follow_redirects=False)
        assert (logout.status_code, logout.headers["location"]) == (303, "/login")
        assert "max-age=0" in logout.headers["set-cookie"].lower()
        assert (await client.get("/login")).status_code == 200
        assert (await client.get("/api/me", headers={"cookie": cookie})).status_code == 401


async def test_the_console_page_is_one_entry_and_the_old_address_leads_to_it(apps: Apps) -> None:
    h = apps()
    async with running(h.app) as client:
        moved = await client.get("/admin/containers", follow_redirects=False)
        assert (moved.status_code, moved.headers["location"]) == (303, "/admin")
        # One address for the page: a trailing slash is redirected, not served as a second copy.
        slashed = await client.get("/admin/", follow_redirects=False)
        assert (slashed.status_code, slashed.headers["location"]) == (303, "/admin")
        await login(client, "admin", ADMIN_PASSWORD)
        page = await client.get("/admin", headers={"accept": "text/html"})
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-store"
        assert 'src="/static/admin.js"' in page.text
        assert "/static/owh.css" in page.text
        assert "<strong>管理员</strong>" in page.text
        for view in ("containers", "tokens", "accounts", "presets", "audit"):
            assert f'id="view-{view}"' in page.text
        script = (STATIC_DIR / "admin.js").read_text(encoding="utf-8")
        assert "setInterval" not in script
        # Admin actions must never point at the operator's own workspace.
        for absent in ("/api/me/container/restart", "/api/me/container/launch"):
            assert absent not in script
        # The column counts requests and long-lived connections; "在途" read as "tasks in progress".
        assert "并发/长连接" in page.text and ">在途<" not in page.text
        # An account is listed by its name, and the name opens the detail card.
        assert "<th>姓名</th>" in page.text and 'id="user-detail"' in page.text
        assert "user-detail-facts" in script and "openUserDetail" in script
        # A badge sits inside its cell. On the cell itself it turned the whole cell into a pill.
        assert re.search(r'"td",\s*null,\s*el\("span",\s*\{\s*class: item\.companion_online', script)


# --- the feeds ------------------------------------------------------------------------


def test_the_companion_flag_is_unknown_without_a_companion_service() -> None:
    assert companion_online(SimpleNamespace(), "alice") is None
    assert companion_online(SimpleNamespace(companion=None), "alice") is None
    bridge = SimpleNamespace(is_online=lambda user_id: user_id == "alice")
    state = SimpleNamespace(companion=SimpleNamespace(bridge=bridge))
    assert companion_online(state, "alice") is True
    assert companion_online(state, "bob") is False


async def test_overview_reports_whether_each_users_companion_is_online(
    apps: Apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = apps()
    h.runtime.add("alice")
    h.runtime.add("bob")
    monkeypatch.setattr(h.app.state.companion.bridge, "is_online", lambda user_id: user_id == "alice")
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        containers = (await client.get("/api/admin/overview")).json()["containers"]
        assert {item["user_id"]: item["companion_online"] for item in containers} == {
            "alice": True,
            "bob": False,
        }


async def test_the_audit_stream_can_be_narrowed_to_one_action_and_one_target(
    apps: Apps,
) -> None:
    h = apps()
    async with running(h.app) as client:
        audit: AuditStore = h.app.state.audit
        await audit.record(action="container.launch", actor="alice", target="alice")
        await audit.record(action="container.stop", actor=None, target="alice", detail="reason=idle")
        await audit.record(action="admin.user_update", actor="admin", target="bob", detail="fields=role")
        await login(client, "admin", ADMIN_PASSWORD)

        stopped = (await client.get("/api/admin/audit?action=container.stop")).json()
        assert [entry["action"] for entry in stopped["items"]] == ["container.stop"]
        assert (stopped["action"], stopped["target"]) == ("container.stop", None)

        # Exact match on both: the one row that is a stop and is about alice.
        both = (await client.get("/api/admin/audit?action=container.stop&target=alice")).json()
        assert [(entry["target"], entry["detail"]) for entry in both["items"]] == [("alice", "reason=idle")]

        assert (await client.get("/api/admin/audit?target=carol")).json()["items"] == []
        assert (await client.get("/api/admin/audit?target=ali")).json()["items"] == []

        actions = (await client.get("/api/admin/audit/actions")).json()["actions"]
        assert {"admin.user_update", "container.launch", "container.stop"} <= set(actions)
        # A filter longer than its column can never match anything.
        assert (await client.get("/api/admin/audit?action=" + "x" * 65)).status_code == 422


async def test_the_console_sends_audit_filters_in_the_request_body(apps: Apps) -> None:
    h = apps()
    url = "/api/admin/audit"
    subject = "11010519491231002X"
    criteria = {"action": "auth.register", "target": subject, "limit": 1, "offset": 0}
    async with running(h.app) as client:
        assert (await client.post(url, json=criteria, headers=ORIGIN)).status_code == 401
        await h.app.state.audit.record(action="auth.register", actor="alice", target=subject)
        await h.app.state.audit.record(action="auth.register", actor="bob", target="bob")
        await login(client, "admin", ADMIN_PASSWORD)

        page = await client.get("/admin")
        assert 'id="au-filters" method="post"' in page.text
        script = (STATIC_DIR / "admin.js").read_text(encoding="utf-8")
        assert 'sendJson("/api/admin/audit", "POST", {' in script

        response = await client.post(url, json=criteria, headers=ORIGIN)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert [entry["target"] for entry in response.json()["items"]] == [subject]
        invalid = await client.post(url, json={**criteria, "limit": True}, headers=ORIGIN)
        assert invalid.status_code == 400


@asynccontextmanager
async def metered(
    tmp_path: Path, database: Database, **overrides: object
) -> AsyncIterator[tuple[AsyncClient, LlmUsageStore, Clock]]:
    """A running app whose LLM ledger is attached, the quota counting in UTC+8 on a hand-moved clock."""
    clock = Clock()
    presets = two_role_presets(tmp_path)
    cfg = settings(
        tmp_path,
        presets_dir=presets,
        bootstrap_admin_id_number=id_number_for("admin"),
        bootstrap_admin_password=ADMIN_PASSWORD,
        llm_quota_utc_offset_hours=8,
        **overrides,
    )
    usage = LlmUsageStore(database, clock=clock, utc_offset_hours=8)
    upstream = httpx.AsyncClient()
    app = create_app(
        cfg,
        database=database,
        runtime=FakeRuntime(clock),
        state_store=InMemoryStateStore(clock=clock),
        llm_proxy=LlmProxyService(cfg, usage, PresetManager(presets), b"k" * 32, upstream),
    )
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                yield client, usage, clock
    finally:
        await upstream.aclose()


async def test_a_quota_update_must_state_both_limits(tmp_path: Path, database: Database) -> None:
    async with metered(tmp_path, database) as (client, usage, _clock):
        await login(client, "admin", ADMIN_PASSWORD)
        url = "/api/admin/quotas/role/default"
        # The update replaces the whole policy: a limit left out would silently become "no limit".
        for body, missing in (
            ({"daily_limit_tokens": 1000}, "monthly_limit_tokens"),
            ({"monthly_limit_tokens": 1000}, "daily_limit_tokens"),
        ):
            refused = await client.put(url, json=body, headers=ORIGIN)
            assert refused.status_code == 400
            assert missing in refused.json()["detail"]
        assert await usage.list_quotas() == []

        # Stating both is the rule; ``null`` is how a caller says "no limit" for one of them.
        accepted = await client.put(
            url, json={"daily_limit_tokens": 1000, "monthly_limit_tokens": None}, headers=ORIGIN
        )
        assert accepted.status_code == 200
        policy = (await usage.list_quotas())[0]
        assert (policy.daily_limit_tokens, policy.monthly_limit_tokens) == (1000, None)


async def test_usage_tells_where_the_quota_day_and_month_begin(tmp_path: Path, database: Database) -> None:
    async with metered(tmp_path, database) as (client, usage, clock):
        # The clock is at 2026-12-05 12:00 UTC. In UTC+8 that is 20:00 on the 5th, so the
        # quota day began at 16:00 UTC on the 4th and the quota month at 16:00 UTC on the 30th.
        before_day = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
        within_day = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)
        for at, tokens in ((before_day, 11), (within_day, 22)):
            await usage.record_usage_now(
                UsageRecord("alice", "default", "user", "m", 0, 0, 0, tokens, 10, 200, created_at=at)
            )
        await login(client, "admin", ADMIN_PASSWORD)

        body = (await client.get("/api/admin/llm/usage")).json()
        assert body["quota_windows"] == {
            "day_start": "2026-12-04T16:00:00+00:00",
            "month_start": "2026-11-30T16:00:00+00:00",
            "utc_offset_hours": 8,
        }
        # The window the API reports is the window the query applies: only the row inside today counts.
        today = (
            await client.get("/api/admin/llm/usage", params={"start": body["quota_windows"]["day_start"], "limit": 1})
        ).json()
        assert (today["summary"]["request_count"], today["summary"]["total_tokens"]) == (1, 22)

        # And it is the same window the quota itself counts in.
        daily_used, monthly_used = await usage.get_usage_totals("alice", now=clock.now())
        assert (daily_used, monthly_used) == (22, 33)


async def test_quota_windows_follow_the_clock_across_a_month_boundary(tmp_path: Path, database: Database) -> None:
    async with metered(tmp_path, database) as (_client, usage, clock):
        assert usage.quota_window_starts(clock.now()) == (
            datetime(2026, 12, 4, 16, tzinfo=timezone.utc),
            datetime(2026, 11, 30, 16, tzinfo=timezone.utc),
        )
        # 2026-12-31 16:30 UTC is already 2027-01-01 00:30 in UTC+8: both windows start over.
        clock.advance(days=26, hours=4, minutes=30)
        assert usage.quota_window_starts(clock.now()) == (
            datetime(2026, 12, 31, 16, tzinfo=timezone.utc),
            datetime(2026, 12, 31, 16, tzinfo=timezone.utc),
        )
