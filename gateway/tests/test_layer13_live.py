"""Layer-13a live test against a real Docker engine and locked DSH image (opt-in).

Enable with ``OPENHARNESS_LIVE_DOCKER=1``. Uses ``OwnShells``, a dedicated network,
and the ``l13live-`` user prefix so any real deployment on the same engine is untouched.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import docker
import httpx
import pytest
from docker.errors import NotFound

from app.audit import AuditStore
from app.config import Settings
from app.db.database import create_database, to_naive_utc
from app.db.models import AuditLog
from app.main import create_app
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.proxy.handshake import HandshakeManager
from app.runtime.activity import ActivityTracker, SessionProbe
from app.runtime.base import (
    VOLUME_HELPER_LABEL,
    VOLUME_HELPER_VALUE,
    ContainerShellExistsError,
    Endpoint,
    InMemoryStateStore,
    container_name,
    volume_name,
)
from app.runtime.duration import RunDurationStore
from app.runtime.safe_sleep import SafeSleepOutcome, safe_sleep_container
from tests._identity_fixtures import account_fields, id_number_for
from tests._live_stack import DSH_IMAGE as IMAGE
from tests._live_stack import (
    GATEWAY_IMAGE,
    OwnShells,
    REPO_ROOT,
    ShellRelays,
    StubLlm as _StubLlm,
    cleanup,
    connect_engine,
    drop_volume,
    exec_in as _exec,
    is_ours as _is_ours,
    llm_door,
    live_mark,
    readiness_in_network,
    require_images,
)

pytestmark = live_mark

PREFIX = f"l13live-{uuid4().hex[:10]}"
NETWORK = f"{PREFIX}-open"
LABELS = {"managed-by": f"openharness-{PREFIX}"}
ALICE = f"{PREFIX}-a"
BOB = f"{PREFIX}-b"
USERS = (ALICE, BOB)
SUBKEY = "sk-live-test-dummy"
GATEWAY_SECRET = b"l13live-unit-test-secret-0123456789abcdef"
SESSION_CWD = "/home/node/.dsh/workspace"


class _Clock:
    def __init__(self) -> None:
        self._offset = timedelta(0)

    def __call__(self) -> datetime:
        return datetime.now(timezone.utc) + self._offset

    def advance(self, **delta: int) -> None:
        self._offset += timedelta(**delta)


@dataclass
class LiveRig:
    client: docker.DockerClient
    workdir: Path
    presets: Path
    spec: Any
    relays: ShellRelays


@dataclass
class GatewayParts:
    backend: OwnShells
    store: InMemoryStateStore
    duration: RunDurationStore
    tracker: ActivityTracker
    audit: AuditStore
    handshake: HandshakeManager
    handshake_http: httpx.AsyncClient
    db: Any
    clock: _Clock
    _closed: bool = field(default=False, repr=False)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.handshake_http.aclose()
        await self.backend.aclose()
        await self.db.dispose()


def _drop_shells(client: docker.DockerClient) -> None:
    for user_id in USERS:
        try:
            c = client.containers.get(container_name(user_id))
            if _is_ours(c, user_id):
                c.remove(force=True, v=True)
        except NotFound:
            pass
        drop_volume(client, user_id)


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveRig]:
    client = connect_engine()
    require_images(client, IMAGE, GATEWAY_IMAGE)
    presets = REPO_ROOT / "data" / "presets"
    if not (presets / "default" / "preset.yaml").is_file():
        pytest.skip("data/presets/default/preset.yaml is missing")
    workdir = tmp_path_factory.mktemp("l13-live")
    spec = PresetInjector(PresetManager(presets), workdir / "rendered").render("default")
    client.networks.create(NETWORK, labels=LABELS)
    relays = ShellRelays(client, NETWORK, LABELS, PREFIX)
    for user_id in USERS:
        relays.ensure(container_name(user_id))
    yield LiveRig(client=client, workdir=workdir, presets=presets, spec=spec, relays=relays)
    cleanup(client, PREFIX)
    client.close()


@pytest.fixture(autouse=True)
def _fresh_shells(live: LiveRig) -> Iterator[None]:
    yield
    _drop_shells(live.client)


async def _gateway(
    live: LiveRig, db_path: Path, *, presets_dir: Path | None = None
) -> GatewayParts:
    settings = Settings(
        data_dir=live.workdir,
        presets_dir=presets_dir or live.presets,
        docker_network=NETWORK,
        allow_insecure_cookies=True,
        container_start_timeout_seconds=120,
        _env_file=None,
    )
    clock = _Clock()
    db = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    await db.migrate()
    store = InMemoryStateStore(clock=clock)
    handshake_http = live.relays.client(follow_redirects=False)
    backend = OwnShells(
        settings,
        user_prefix=f"{PREFIX}-",
        readiness=readiness_in_network(live.client, NETWORK, LABELS),
        secrets=lambda _name: SUBKEY,
        gateway_secret=GATEWAY_SECRET,
    )
    handshake = HandshakeManager(backend, handshake_http)
    tracker = ActivityTracker(store, SessionProbe(handshake, client=handshake_http), clock=clock)
    duration = RunDurationStore(db, clock=clock)
    audit = AuditStore(db)
    return GatewayParts(
        backend=backend,
        store=store,
        duration=duration,
        tracker=tracker,
        audit=audit,
        handshake=handshake,
        handshake_http=handshake_http,
        db=db,
        clock=clock,
    )


async def _rpc(
    http: httpx.AsyncClient,
    authority: str,
    cookie: str,
    method: str,
    args: dict[str, Any],
    timeout: float = 60.0,
) -> Any:
    body = {
        "type": "client-request",
        "rpcId": f"l13live-{uuid4().hex[:10]}",
        "method": method,
        "payload": {"args": args},
    }
    response = await http.post(
        f"http://{authority}/api/{method}",
        json=body,
        headers={
            "Host": authority,
            "X-Forwarded-Host": authority,
            "X-Forwarded-Proto": "http",
            "Cookie": cookie,
        },
        timeout=timeout,
    )
    assert response.status_code == 200, (method, response.status_code, response.text[:300])
    return response.json()


def _value(envelope: Any) -> Any:
    result = envelope.get("result") if isinstance(envelope, dict) else None
    return result.get("value") if isinstance(result, dict) and result.get("ok") is True else None


async def test_live_redacted_logs_and_volume_measure_and_gated_delete(
    live: LiveRig, tmp_path: Path
) -> None:
    gw = await _gateway(live, tmp_path / "l13.db")
    try:
        ep = await gw.backend.ensure_running(ALICE, role="default", spec=live.spec)
        assert isinstance(ep, Endpoint)

        # 1. Redacted tail logs never leak launch token.
        from app.runtime.token_extractor import extract_launch_token

        raw_logs = await gw.backend.read_tail_logs(ALICE, lines=200)
        raw_token = extract_launch_token(raw_logs)
        assert raw_token is not None
        clean_logs, truncated = await gw.backend.read_redacted_tail_logs(ALICE, lines=200)
        assert isinstance(truncated, bool)
        assert "token=[REDACTED]" in clean_logs
        assert raw_token not in clean_logs

        # 2. Write sentinel file inside personal volume and measure via helper container.
        _exec(
            live.client,
            ALICE,
            "sh",
            "-c",
            f"mkdir -p {SESSION_CWD} && printf 'keep-me-13a' > {SESSION_CWD}/sentinel.txt",
        )
        measurement = await gw.backend.measure_volume(ALICE, image=IMAGE)
        assert measurement.bytes_used >= 11
        assert measurement.file_count >= 1
        # Helper container must be cleaned up and never use managed-by=openharness.
        assert live.client.containers.list(
            all=True, filters={"label": f"{VOLUME_HELPER_LABEL}={VOLUME_HELPER_VALUE}", "name": f"owh-volprobe-{PREFIX}-"}
        ) == []
        assert all(c.user_id == ALICE for c in await gw.backend.list_managed())

        # 3. Safe sleep stops idle container; remove-shell preserves volume; delete_volume gates work.
        res = await safe_sleep_container(
            gw.backend,
            gw.tracker,
            ALICE,
            reason="admin_sleep",
            actor="admin",
            audit=gw.audit,
            duration=gw.duration,
            handshake=gw.handshake,
        )
        assert res.outcome is SafeSleepOutcome.STOPPED

        with pytest.raises(ContainerShellExistsError):
            await gw.backend.delete_volume(ALICE)

        await gw.backend.remove(ALICE)
        with pytest.raises(NotFound):
            live.client.containers.get(container_name(ALICE))
        assert volume_name(ALICE) in {v.name for v in await gw.backend.list_managed_volumes()}

        # Re-launch verifies personal file survived shell removal, then stop+remove+delete volume.
        await gw.backend.ensure_running(ALICE, role="default", spec=live.spec)
        out = _exec(live.client, ALICE, "cat", f"{SESSION_CWD}/sentinel.txt")
        assert b"keep-me-13a" in out
        await gw.backend.stop(ALICE)
        await gw.backend.remove(ALICE)
        await gw.backend.delete_volume(ALICE)
        assert volume_name(ALICE) not in {v.name for v in await gw.backend.list_managed_volumes()}
    finally:
        await gw.aclose()


async def test_live_safe_sleep_skips_busy_dsh_turn(
    live: LiveRig, tmp_path: Path
) -> None:
    gw = await _gateway(live, tmp_path / "l13_busy.db")
    stub = _StubLlm("127.0.0.1")
    stub.start()
    door: Any = None
    try:
        door = llm_door(live.client, NETWORK, LABELS, PREFIX, stub.port)
        ep = await gw.backend.ensure_running(BOB, role="default", spec=live.spec)
        cookie = await gw.handshake.get_cookie(BOB, ep, ep.authority, "http")
        created = _value(
            await _rpc(
                gw.handshake_http,
                ep.authority,
                cookie,
                "session/create",
                {"request": {"cwd": SESSION_CWD}},
            )
        )
        assert isinstance(created, dict) and created.get("sessionId"), created
        session_id = str(created["sessionId"])

        stub.reset("slow")
        stub.hold = 15.0
        ack = _value(
            await _rpc(
                gw.handshake_http,
                ep.authority,
                cookie,
                "session/prompt",
                {
                    "request": {
                        "requestId": uuid4().hex,
                        "sessionId": session_id,
                        "mode": "queue",
                        "content": [{"type": "text", "text": "OWH_L13LIVE_BUSY 请照做。"}],
                    }
                },
            )
        )
        assert isinstance(ack, dict) and ack.get("accepted") is True, ack

        deadline = time.monotonic() + 15.0
        running = False
        while time.monotonic() < deadline:
            listed = _value(
                await _rpc(
                    gw.handshake_http,
                    ep.authority,
                    cookie,
                    "session/list",
                    {"_request": {}},
                )
            )
            items = listed.get("items") if isinstance(listed, dict) else []
            hit = next((item for item in items or [] if item.get("sessionId") == session_id), None)
            if hit and hit.get("running") is True:
                running = True
                break
            await asyncio.sleep(0.25)
        assert running is True

        res = await safe_sleep_container(gw.backend, gw.tracker, BOB, reason="admin_sleep")
        assert res.outcome is SafeSleepOutcome.BUSY
    finally:
        if door is not None:
            door.remove(force=True, v=True)
        stub.stop()
        await gw.aclose()


@pytest.mark.usefixtures("named_test_accounts")
async def test_live_admin_api_end_to_end_ops_flow(
    live: LiveRig, tmp_path: Path
) -> None:
    presets = tmp_path / "presets"
    shutil.copytree(live.presets / "default", presets / "default")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = Settings(
        data_dir=data_dir,
        presets_dir=presets,
        docker_network=NETWORK,
        allow_insecure_cookies=True,
        reaper_enabled=False,
        volume_scan_enabled=False,
        container_start_timeout_seconds=120,
        bootstrap_admin_id_number=id_number_for("admin"),
        bootstrap_admin_password="admin-password-123",
        _env_file=None,
    )
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 'e2e.db').as_posix()}")
    await db.migrate()
    handshake_http = live.relays.client(follow_redirects=False)
    backend = OwnShells(
        cfg,
        user_prefix=f"{PREFIX}-",
        readiness=readiness_in_network(live.client, NETWORK, LABELS),
        secrets=lambda _name: SUBKEY,
        gateway_secret=GATEWAY_SECRET,
    )
    injector = PresetInjector(
        PresetManager(presets),
        data_dir / "rendered",
        llm_base_url=cfg.llm_internal_base_url,
    )
    probe = SessionProbe(
        HandshakeManager(backend, handshake_http),
        client=handshake_http,
        timeout=cfg.session_probe_timeout_seconds,
    )
    app = create_app(
        cfg,
        database=db,
        runtime=backend,
        preset_injector=injector,
        proxy_http_client=handshake_http,
        session_probe=probe,
        docker_ping=backend.ping,
    )
    try:
        async with app.router.lifespan_context(app):
            account = await app.state.auth.create_user(
                **account_fields(ALICE), password="alice-test-123", role="default"
            )
            assert account.user_id == ALICE
            spec = injector.render_for_user("default", ALICE)
            await backend.ensure_running(ALICE, role="default", spec=spec)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"origin": "http://test"},
            ) as client:
                login_resp = await client.post(
                    "/login",
                    json={
                        "id_number": id_number_for("admin"),
                        "password": "admin-password-123",
                    },
                    headers={"accept": "application/json"},
                )
                assert login_resp.status_code == 200

                page = await client.get("/admin", headers={"accept": "text/html"})
                assert page.status_code == 200
                for marker in ("容器与运维", "storage-panel", "log-dialog", "delete-volume-dialog"):
                    assert marker in page.text

                logs_resp = await client.get(f"/api/admin/containers/{ALICE}/logs?lines=200")
                assert logs_resp.status_code == 200
                assert "token=[REDACTED]" in logs_resp.json()["logs"]

                restart_resp = await client.post(f"/api/admin/containers/{ALICE}/restart")
                assert restart_resp.status_code == 200, restart_resp.text

                batch_resp = await client.post("/api/admin/roles/default/sleep-idle")
                assert batch_resp.status_code == 200, batch_resp.text
                assert ALICE in batch_resp.json()["stopped"]

                blocked_del = await client.post(
                    f"/api/admin/volumes/{ALICE}/delete",
                    json={"confirm_user_id": ALICE, "reason": "live e2e"},
                )
                assert blocked_del.status_code == 409

                rm_resp = await client.post(
                    f"/api/admin/containers/{ALICE}/remove-shell",
                    json={"confirm": True},
                )
                assert rm_resp.status_code == 200

                scanned = await app.state.volume_scanner.scan_once()
                assert scanned >= 1
                st_resp = await client.get("/api/admin/storage")
                assert st_resp.status_code == 200
                st_data = st_resp.json()
                assert st_data["host_disk"]["level"] in {"ok", "warn", "crit"}
                alice_vol = next(v for v in st_data["volumes"] if v["user_id"] == ALICE)
                assert alice_vol["can_delete"] is True
                assert alice_vol["bytes_used"] is not None and alice_vol["bytes_used"] >= 0

                ok_del = await client.post(
                    f"/api/admin/volumes/{ALICE}/delete",
                    json={"confirm_user_id": ALICE, "reason": "live e2e"},
                )
                assert ok_del.status_code == 200
                assert volume_name(ALICE) not in {
                    v.name for v in await backend.list_managed_volumes()
                }

                # Verify volume.delete audit row survives retention prune.
                from sqlalchemy import select

                async with db.session_factory() as session:
                    rows = (await session.scalars(select(AuditLog))).all()
                    for row in rows:
                        row.created_at = to_naive_utc(
                            datetime.now(timezone.utc) - timedelta(days=90)
                        )
                    await session.commit()
                await app.state.audit.prune(before=datetime.now(timezone.utc) - timedelta(days=30))
                remaining = await app.state.audit.recent(limit=20)
                assert any(
                    r.action == "volume.delete" and r.target == ALICE and (r.detail or "").endswith(" reason=live e2e")
                    for r in remaining
                )
    finally:
        await handshake_http.aclose()
        await db.dispose()
