"""Offline tests for Layer 13a: DockerBackend volume ops, VolumeScanner, and admin_ops routes."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import docker.errors
import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.audit import AuditStore
from app.auth.local_db import LocalDBAuth
from app.config import Settings
from app.db.database import Database, to_naive_utc
from app.db.models import AuditLog, VolumeUsageCache
from app.main import create_app
from app.presets.injector import PresetInjector
from app.presets.manager import PresetLoadError, PresetManager
from app.presets.schemas import ContainerLaunchSpec
from app.runtime.activity import ActivityTracker, SessionProbe
from app.runtime.base import (
    MANAGED_BY,
    MANAGED_BY_LABEL,
    USER_LABEL,
    VOLUME_HELPER_LABEL,
    VOLUME_HELPER_VALUE,
    BackendError,
    ContainerShellExistsError,
    ContainerStillRunningError,
    Endpoint,
    InMemoryStateStore,
    ManagedContainer,
    ManagedVolume,
    NotFoundError,
    RuntimeBackend,
    UnmanagedVolumeError,
    VolumeMeasurement,
    container_name,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend
from app.runtime.duration import RunDurationStore
from app.runtime.volumes import VolumeScanner, VolumeUsageStore, read_host_disk
from tests._identity_fixtures import id_number_for

pytestmark = pytest.mark.usefixtures("named_test_accounts")

GATEWAY_DIR = Path(__file__).resolve().parents[1]
SEED_PRESETS = GATEWAY_DIR.parent / "data" / "presets"
IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
START = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)


class _Clock:
    def __init__(self, initial: datetime = START) -> None:
        self._now = initial

    def __call__(self) -> datetime:
        return self._now

    def advance(self, **delta: int) -> None:
        self._now += timedelta(**delta)


# --- Fake Docker engine for DockerBackend volume / helper / remove tests ---


class _FakeVol:
    def __init__(self, name: str, labels: dict[str, str], engine: _FakeDockerEngine) -> None:
        self.name = name
        self.attrs = {"Labels": dict(labels), "CreatedAt": "2026-12-10T08:00:00Z"}
        self._engine = engine

    def remove(self, force: bool = False) -> None:
        self._engine.volume_removals.append((self.name, force))
        self._engine.volumes_store.pop(self.name, None)


class _FakeHelperOrShell:
    def __init__(
        self,
        name: str,
        image: str,
        labels: dict[str, str],
        kwargs: dict[str, Any],
        engine: _FakeDockerEngine,
    ) -> None:
        self.name = name
        self.kwargs = kwargs
        self.attrs: dict[str, Any] = {
            "Id": f"{len(engine.created) + 1:064x}",
            "Name": f"/{name}",
            "Created": 1764900000,
            "Image": "sha256:fake",
            "Config": {"Image": image, "Labels": dict(labels)},
            "HostConfig": {"NetworkMode": kwargs.get("network") or kwargs.get("network_mode", "none")},
            "State": {"Status": "created", "Running": False, "ExitCode": 0},
            "NetworkSettings": {"Ports": {}, "Networks": {}},
        }
        self._engine = engine

    def start(self) -> None:
        self.attrs["State"]["Status"] = "running"
        self.attrs["State"]["Running"] = True

    def stop(self, timeout: int | None = None) -> None:
        self.attrs["State"]["Status"] = "exited"
        self.attrs["State"]["Running"] = False

    def wait(self, timeout: float | None = None) -> dict[str, int]:
        return {"StatusCode": self._engine.probe_exit_code}

    def logs(self, stdout: bool = True, stderr: bool = True, tail: Any = "all") -> bytes:
        return (self._engine.probe_output + "\n").encode("utf-8")

    def remove(self, v: bool = False, link: bool = False, force: bool = False) -> None:
        self._engine.container_removals.append((self.name, v, force))
        self._engine.containers_store.pop(self.name, None)


class _FakeDockerEngine:
    def __init__(self) -> None:
        self.containers_store: dict[str, _FakeHelperOrShell] = {}
        self.volumes_store: dict[str, _FakeVol] = {}
        self.created: list[_FakeHelperOrShell] = []
        self.container_removals: list[tuple[str, bool, bool]] = []
        self.volume_removals: list[tuple[str, bool]] = []
        self.probe_exit_code = 0
        self.probe_output = json.dumps(
            {
                "bytes": 67 * 1024 * 1024,
                "files": 1234,
                "walk_ms": 140,
                "total_bytes": 1024 * 1024 * 1024 * 1000,
                "free_bytes": 1024 * 1024 * 1024 * 900,
            }
        )
        self.containers = _FakeContainersApi(self)
        self.volumes = _FakeVolumesApi(self)
        self.images = _FakeImagesApi()

    def close(self) -> None:
        return None


class _FakeContainersApi:
    def __init__(self, engine: _FakeDockerEngine) -> None:
        self._engine = engine

    def create(self, image: str, **kwargs: Any) -> _FakeHelperOrShell:
        name = kwargs["name"]
        c = _FakeHelperOrShell(name, image, kwargs.get("labels") or {}, kwargs, self._engine)
        self._engine.containers_store[name] = c
        self._engine.created.append(c)
        return c

    def get(self, name: str) -> _FakeHelperOrShell:
        c = self._engine.containers_store.get(name)
        if c is None:
            raise docker.errors.NotFound(name)
        return c

    def list(
        self, all: bool = False, filters: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[_FakeHelperOrShell]:
        selectors = (filters or {}).get("label") or []
        if isinstance(selectors, str):
            selectors = [selectors]
        out = []
        for c in self._engine.containers_store.values():
            labels = c.attrs["Config"]["Labels"]
            if all_match(labels, selectors):
                out.append(c)
        return out


class _FakeVolumesApi:
    def __init__(self, engine: _FakeDockerEngine) -> None:
        self._engine = engine

    def get(self, name: str) -> _FakeVol:
        v = self._engine.volumes_store.get(name)
        if v is None:
            raise docker.errors.NotFound(name)
        return v

    def create(self, name: str, labels: dict[str, str] | None = None) -> _FakeVol:
        v = _FakeVol(name, labels or {}, self._engine)
        self._engine.volumes_store[name] = v
        return v

    def list(self, filters: dict[str, Any] | None = None) -> list[_FakeVol]:
        selectors = (filters or {}).get("label") or []
        if isinstance(selectors, str):
            selectors = [selectors]
        return [
            v
            for v in self._engine.volumes_store.values()
            if all_match(v.attrs["Labels"], selectors)
        ]


class _FakeImagesApi:
    def get(self, name: str) -> object:
        return object()


def all_match(labels: dict[str, str], selectors: list[str]) -> bool:
    for sel in selectors:
        k, _, v = sel.partition("=")
        if labels.get(k) != v:
            return False
    return True


def _make_docker_backend(tmp_path: Path, engine: _FakeDockerEngine) -> DockerBackend:
    cfg = Settings(data_dir=tmp_path, allow_insecure_cookies=True, _env_file=None)
    return DockerBackend(
        cfg,
        client_factory=lambda _timeout: engine,
        readiness=lambda _ep: asyncio.sleep(0, result=True),
        secrets=lambda _name: "sk-test",
        gateway_secret=b"0123456789abcdef0123456789abcdef",
    )


async def test_docker_backend_helper_container_has_no_managed_label_and_cleans_up(
    tmp_path: Path,
) -> None:
    engine = _FakeDockerEngine()
    engine.volumes.create(
        "dsh-home-alice", labels={MANAGED_BY_LABEL: MANAGED_BY, USER_LABEL: "alice"}
    )
    engine.volumes.create(
        "unrelated-vol", labels={MANAGED_BY_LABEL: MANAGED_BY, USER_LABEL: "bob"}
    )
    backend = _make_docker_backend(tmp_path, engine)
    try:
        vols = await backend.list_managed_volumes()
        assert [v.user_id for v in vols] == ["alice"]

        seen_during_probe: list[dict[str, str]] = []
        orig_wait = _FakeHelperOrShell.wait

        def spy_wait(self_c: _FakeHelperOrShell, timeout: float | None = None) -> dict[str, int]:
            seen_during_probe.append(dict(self_c.attrs["Config"]["Labels"]))
            # While helper container exists, list_managed() MUST exclude it.
            assert engine.containers.list(all=True, filters={"label": f"{MANAGED_BY_LABEL}={MANAGED_BY}"}) == []
            return orig_wait(self_c, timeout=timeout)

        _FakeHelperOrShell.wait = spy_wait  # type: ignore[method-assign]
        try:
            m = await backend.measure_volume("alice", image=IMAGE)
        finally:
            _FakeHelperOrShell.wait = orig_wait  # type: ignore[method-assign]

        assert m.bytes_used == 67 * 1024 * 1024
        assert m.file_count == 1234
        assert seen_during_probe == [{VOLUME_HELPER_LABEL: VOLUME_HELPER_VALUE}]
        assert MANAGED_BY_LABEL not in seen_during_probe[0]
        assert await backend.list_managed() == []
        # Helper container was removed cleanly afterwards and left no containers behind.
        assert engine.containers_store == {}
        assert len(engine.container_removals) == 1
        assert engine.container_removals[0][1] is False  # v=False
    finally:
        await backend.aclose()


async def test_docker_backend_remove_never_deletes_volume_and_delete_volume_enforces_shell_gate(
    tmp_path: Path,
) -> None:
    engine = _FakeDockerEngine()
    backend = _make_docker_backend(tmp_path, engine)
    try:
        engine.volumes.create(
            "dsh-home-alice", labels={MANAGED_BY_LABEL: MANAGED_BY, USER_LABEL: "alice"}
        )
        shell = engine.containers.create(
            IMAGE,
            name=container_name("alice"),
            labels={MANAGED_BY_LABEL: MANAGED_BY, USER_LABEL: "alice"},
            network="openharness",
        )
        shell.attrs["NetworkSettings"]["Networks"] = {"openharness": {"IPAddress": "172.18.0.5"}}
        shell.start()

        # Running shell -> remove() refuses, delete_volume() refuses.
        with pytest.raises(ContainerStillRunningError):
            await backend.remove("alice")
        with pytest.raises(ContainerShellExistsError):
            await backend.delete_volume("alice")

        # Stop shell -> delete_volume() STILL refuses while stopped shell exists.
        await backend.stop("alice")
        with pytest.raises(ContainerShellExistsError):
            await backend.delete_volume("alice")

        # Remove shell -> MUST pass v=False, force=False and keep volume intact.
        await backend.remove("alice")
        assert engine.container_removals == [(container_name("alice"), False, False)]
        assert "dsh-home-alice" in engine.volumes_store

        # Now delete_volume() succeeds; unmanaged volume is rejected.
        await backend.delete_volume("alice")
        assert "dsh-home-alice" not in engine.volumes_store
        assert engine.volume_removals == [("dsh-home-alice", False)]

        engine.volumes.create("dsh-home-bob", labels={"other": "1"})
        with pytest.raises(UnmanagedVolumeError):
            await backend.delete_volume("bob")
        with pytest.raises(NotFoundError):
            await backend.delete_volume("carol")
    finally:
        await backend.aclose()


# --- VolumeScanner startup deferral & disk alert isolation ---


async def test_volume_scanner_defers_startup_scan_when_cache_is_fresh(
    tmp_path: Path, database: Database
) -> None:
    await database.migrate()
    clock = _Clock()
    store = VolumeUsageStore(database, clock=clock)
    await store.upsert(
        VolumeMeasurement("alice", "dsh-home-alice", 1000, 5, 10000, 9000, 20),
        scanned_at=START - timedelta(minutes=10),
    )

    class _CountingRuntime(RuntimeBackend):
        def __init__(self) -> None:
            self.scans = 0

        async def ensure_running(self, user_id: str, *, role: str, spec: ContainerLaunchSpec) -> Endpoint:
            return Endpoint("127.0.0.1", 3080)

        async def get_endpoint(self, user_id: str) -> Endpoint | None:
            return None

        async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
            return None

        async def read_tail_logs(self, user_id: str, lines: int = 2000) -> str:
            return ""

        async def stop(self, user_id: str) -> None:
            return None

        async def remove(self, user_id: str) -> None:
            return None

        async def list_managed(self) -> list[ManagedContainer]:
            return []

        async def list_managed_volumes(self) -> list[ManagedVolume]:
            self.scans += 1
            return []

        async def ping(self) -> None:
            return None

    cfg = Settings(
        data_dir=tmp_path,
        allow_insecure_cookies=True,
        volume_scan_interval_minutes=60,
        volume_scan_cooldown_seconds=300,
        _env_file=None,
    )
    rt = _CountingRuntime()
    scanner = VolumeScanner(rt, store, cfg, image_resolver=lambda: IMAGE, clock=clock)
    delay = await scanner._initial_delay_seconds()
    # 60m interval - 10m age = ~3000s deferral on restart.
    assert delay == pytest.approx(3000.0, abs=1.0)

    scanner.start()
    await asyncio.sleep(0.05)
    assert rt.scans == 0  # did NOT scan immediately on startup!
    await scanner.aclose()

    # Cooldown prevents rapid manual re-trigger when last scan was 10m ago (>300s) -> allowed!
    started, status, _ = await scanner.trigger_manual_scan()
    assert (started, status) == (True, "started")
    await asyncio.sleep(0.05)
    assert rt.scans == 1
    # Immediate second trigger hits cooldown (300s).
    started2, status2, rem2 = await scanner.trigger_manual_scan()
    assert started2 is False
    assert status2 == "cooldown"
    assert rem2 > 0
    await scanner.aclose()


def test_host_disk_alert_uses_data_dir_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Usage = type(shutil.disk_usage(tmp_path))
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: Usage(total=1000, used=920, free=80),
    )
    status = read_host_disk(tmp_path, warn_pct=80, crit_pct=90)
    assert status.used_percent == 92.0
    assert status.level == "crit"


# --- Admin Ops Routes ---


class _OpsFakeRuntime(RuntimeBackend):
    def __init__(self, clock: _Clock) -> None:
        self._clock = clock
        self.containers: dict[str, ManagedContainer] = {}
        self.volumes: dict[str, ManagedVolume] = {}
        self.logs: dict[str, str] = {}
        self.ready: set[str] = set()
        self.stop_calls: list[str] = []
        self.remove_calls: list[str] = []
        self.delete_volume_calls: list[str] = []
        self.ensure_calls: list[tuple[str, str]] = []
        self.invalidated: list[str] = []

    def add_container(self, user_id: str, *, role: str = "default", state: str = "running") -> None:
        self.containers[user_id] = ManagedContainer(
            user_id=user_id,
            name=container_name(user_id),
            container_id=(user_id * 10)[:64],
            state=state,
            image=IMAGE,
            role=role,
            created_at=self._clock(),
            finished_at=self._clock() if state != "running" else None,
            exit_code=0,
        )
        if state == "running":
            self.ready.add(user_id)
        self.volumes.setdefault(user_id, ManagedVolume(user_id=user_id, name=volume_name(user_id)))

    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        self.ensure_calls.append((user_id, role))
        self.add_container(user_id, role=role, state="running")
        return Endpoint("127.0.0.1", 3080)

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        c = self.containers.get(user_id)
        return Endpoint("127.0.0.1", 3080) if c and c.running else None

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        return Endpoint("127.0.0.1", 3080) if user_id in self.ready else None

    def invalidate_ready(self, user_id: str) -> None:
        self.ready.discard(user_id)
        self.invalidated.append(user_id)

    async def read_tail_logs(self, user_id: str, lines: int = 2000) -> str:
        if user_id not in self.containers:
            raise NotFoundError(user_id)
        return "\n".join(self.logs.get(user_id, "").splitlines()[-lines:])

    async def stop(self, user_id: str) -> None:
        self.stop_calls.append(user_id)
        self.ready.discard(user_id)
        c = self.containers.get(user_id)
        if c is not None:
            self.containers[user_id] = ManagedContainer(
                user_id=c.user_id,
                name=c.name,
                container_id=c.container_id,
                state="exited",
                image=c.image,
                role=c.role,
                created_at=c.created_at,
                finished_at=self._clock(),
                exit_code=0,
            )

    async def remove(self, user_id: str) -> None:
        c = self.containers.get(user_id)
        if c is not None and c.running:
            raise ContainerStillRunningError(user_id)
        self.remove_calls.append(user_id)
        self.ready.discard(user_id)
        self.containers.pop(user_id, None)

    async def list_managed(self) -> list[ManagedContainer]:
        return list(self.containers.values())

    async def list_managed_volumes(self) -> list[ManagedVolume]:
        return list(self.volumes.values())

    async def measure_volume(
        self, user_id: str, *, image: str, timeout: float = 30.0
    ) -> VolumeMeasurement:
        return VolumeMeasurement(
            user_id=user_id,
            volume_name=volume_name(user_id),
            bytes_used=123456,
            file_count=10,
            fs_total_bytes=10**12,
            fs_free_bytes=9 * 10**11,
            scan_ms=50,
        )

    async def delete_volume(self, user_id: str) -> None:
        if user_id in self.containers:
            raise ContainerShellExistsError(user_id)
        if user_id not in self.volumes:
            raise NotFoundError(user_id)
        self.delete_volume_calls.append(user_id)
        self.volumes.pop(user_id, None)

    async def ping(self) -> None:
        return None


def _build_ops_app(
    tmp_path: Path,
    database: Database,
    *,
    dsh_handler: Any,
    clock: _Clock,
):
    presets = tmp_path / "presets"
    shutil.copytree(SEED_PRESETS / "default", presets / "default")
    cfg = Settings(
        data_dir=tmp_path / "data",
        presets_dir=presets,
        allow_insecure_cookies=True,
        reaper_enabled=False,
        volume_scan_enabled=False,
        bootstrap_admin_id_number=id_number_for("admin"),
        bootstrap_admin_password="admin-password-123",
        _env_file=None,
    )
    rt = _OpsFakeRuntime(clock)
    store = InMemoryStateStore(clock=clock)
    probe_client = httpx.AsyncClient(transport=httpx.MockTransport(dsh_handler))
    handshake = _DummyCookies()
    probe = SessionProbe(handshake, client=probe_client)
    tracker = ActivityTracker(store, probe, clock=clock)
    injector = PresetInjector(PresetManager(presets), cfg.data_dir / "rendered", llm_base_url=cfg.llm_internal_base_url)

    app = create_app(
        cfg,
        database=database,
        runtime=rt,
        state_store=store,
        preset_injector=injector,
        session_probe=probe,
        activity=tracker,
        docker_ping=rt.ping,
    )
    app.state.handshake = handshake
    return app, rt, store, handshake, probe_client


class _DummyCookies:
    def __init__(self) -> None:
        self.invalidated: list[str] = []

    async def get_cookie(
        self,
        user_id: str,
        endpoint: Endpoint,
        authority_host: str,
        proto: str,
        *,
        stale_cookie: str | None = None,
    ) -> str:
        return "dsh-auth-sid=ok"

    def invalidate_entry(self, user_id: str, dial_authority: str, authority_host: str, proto: str) -> None:
        pass

    def invalidate(self, user_id: str) -> None:
        self.invalidated.append(user_id)


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/login",
        json={"id_number": id_number_for("admin"), "password": "admin-password-123"},
        headers={"accept": "application/json"},
    )
    assert resp.status_code == 200


async def test_admin_ops_single_container_and_role_batch_and_logs(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await database.migrate()
    clock = _Clock()
    busy_users = {"bob"}

    def dsh(request: httpx.Request) -> httpx.Response:
        # Host header isn't distinct per user in _OpsFakeRuntime, so toggle via test flag.
        is_busy = "bob" in busy_users and getattr(dsh, "current_busy", False)
        return httpx.Response(
            200,
            json={
                "type": "server-response",
                "result": {"ok": True, "value": {"items": [{"running": is_busy}]}},
            },
        )

    app, rt, store, handshake, probe_client = _build_ops_app(
        tmp_path, database, dsh_handler=dsh, clock=clock
    )
    try:
        async with app.router.lifespan_context(app):
            auth: LocalDBAuth = app.state.auth
            alice = await auth.create_user(
                id_number=id_number_for("alice"),
                password="alice-password-123",
                role="default",
                full_name="Alice",
                department="Eng",
                phone="13800138001",
            )
            bob = await auth.create_user(
                id_number=id_number_for("bob"),
                password="bob-password-123",
                role="default",
                full_name="Bob",
                department="Eng",
                phone="13800138002",
            )
            rt.add_container(alice.user_id, role="default")
            rt.add_container(bob.user_id, role="default")
            rt.logs[alice.user_id] = "dsh web: http://x/?token=supersecret\nready"

            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                headers={"origin": "http://test"},
            ) as client:
                # Requires admin auth.
                assert (await client.post(f"/api/admin/containers/{alice.user_id}/sleep")).status_code == 401
                await _login_admin(client)

                # Safe sleep skips when busy.
                dsh.current_busy = True  # type: ignore[attr-defined]
                res_busy = await client.post(f"/api/admin/containers/{bob.user_id}/sleep")
                assert res_busy.status_code == 409
                assert res_busy.json()["outcome"] == "busy"
                assert bob.user_id not in rt.stop_calls

                # Safe sleep succeeds when idle; safe restart succeeds and ensures running.
                dsh.current_busy = False  # type: ignore[attr-defined]
                with monkeypatch.context() as patch:
                    patch.setattr(
                        "app.routes.admin_ops.render_user_spec",
                        AsyncMock(side_effect=PresetLoadError("broken preset")),
                    )
                    failed = await client.post(f"/api/admin/containers/{alice.user_id}/restart")
                    assert failed.status_code == 503
                    assert alice.user_id not in rt.stop_calls
                monkeypatch.setattr(auth, "list_users", AsyncMock(side_effect=AssertionError("full scan")))
                res_restart = await client.post(f"/api/admin/containers/{alice.user_id}/restart")
                assert res_restart.status_code == 200
                assert rt.ensure_calls == [(alice.user_id, "default")]

                # Disabled account cannot restart.
                await auth.update_user(bob.user_id, is_disabled=True)
                res_disabled = await client.post(f"/api/admin/containers/{bob.user_id}/restart")
                assert res_disabled.status_code == 409

                auth.list_users.assert_not_awaited()
                # Redacted tail logs scrub token and write audit.
                res_logs = await client.get(f"/api/admin/containers/{alice.user_id}/logs?lines=50")
                assert res_logs.status_code == 200
                assert "supersecret" not in res_logs.json()["logs"]
                assert "token=[REDACTED]" in res_logs.json()["logs"]

                # Force-stop requires confirm=true, invalidates ready + handshake caches.
                assert (await client.post(f"/api/admin/containers/{bob.user_id}/force-stop", json={})).status_code == 400
                handshake.invalidated.clear()
                res_fstop = await client.post(
                    f"/api/admin/containers/{bob.user_id}/force-stop",
                    json={"confirm": True, "reason": "stuck"},
                )
                assert res_fstop.status_code == 200
                assert bob.user_id in rt.invalidated
                assert bob.user_id in handshake.invalidated

                # Remove-shell refuses running alice, succeeds on stopped bob, invalidates ready + handshake.
                res_rm_running = await client.post(
                    f"/api/admin/containers/{alice.user_id}/remove-shell",
                    json={"confirm": True},
                )
                assert res_rm_running.status_code == 409
                handshake.invalidated.clear()
                res_rm_bob = await client.post(
                    f"/api/admin/containers/{bob.user_id}/remove-shell",
                    json={"confirm": True},
                )
                assert res_rm_bob.status_code == 200
                assert bob.user_id in rt.remove_calls
                assert bob.user_id in handshake.invalidated

                # Batch role sleep-idle stops remaining idle container alice.
                res_batch = await client.post("/api/admin/roles/default/sleep-idle")
                assert res_batch.status_code == 200
                assert res_batch.json()["stopped"] == [alice.user_id]
    finally:
        await probe_client.aclose()


@pytest.fixture
async def storage_admin(tmp_path: Path, database: Database):
    await database.migrate()
    app, rt, _, _, probe = _build_ops_app(
        tmp_path, database, dsh_handler=lambda _: httpx.Response(500), clock=_Clock()
    )
    try:
        async with app.router.lifespan_context(app):
            rt.volumes["u-orphan"] = ManagedVolume("u-orphan", volume_name("u-orphan"))
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test", headers={"origin": "http://test"}
            ) as client:
                await _login_admin(client)
                yield app, rt, client
    finally:
        await probe.aclose()


async def test_storage_overview(storage_admin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, rt, client = storage_admin
    # Even if helper FS reports 90% free, host disk alert MUST strictly reflect data_dir!
    Usage = type(shutil.disk_usage(tmp_path))
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(total=1000, used=850, free=150))
    rt.add_container("u-run", state="running")
    rt.add_container("u-stop", state="exited")
    await app.state.volume_store.upsert(
        VolumeMeasurement("u-orphan", volume_name("u-orphan"), 3000 * 1024 * 1024, 500, 10**12, 9 * 10**11, 120),
        scanned_at=START,
    )
    # Overview exposes disk_alert + retention days.
    ov = (await client.get("/api/admin/overview")).json()
    assert ov["disk_alert"]["level"] == "warn"
    assert ov["container_runs_retention_days"] == 90

    # Storage lists all 3 volumes (running, stopped, none) sorted by size desc, unscanned last.
    st = (await client.get("/api/admin/storage")).json()
    assert st["host_disk"]["level"] == "warn"
    assert [v["user_id"] for v in st["volumes"]] == ["u-orphan", "u-run", "u-stop"]
    assert st["volumes"][0]["can_delete"] is True
    assert st["volumes"][0]["high_usage"] is True
    assert st["volumes"][1]["can_delete"] is False
    assert st["volumes"][1]["bytes_used"] is None


async def test_volume_delete_gates(storage_admin) -> None:
    _, rt, client = storage_admin
    rt.add_container("u-run", state="running")
    rt.add_container("u-stop", state="exited")
    for uid, confirm, reason, expected in (
        ("u-run", "u-run", "cleanup", 409),
        ("u-stop", "u-stop", "cleanup", 409),
        ("u-orphan", "wrong", "cleanup", 400),
        ("u-orphan", "u-orphan", "   ", 400),
    ):
        result = await client.post(
            f"/api/admin/volumes/{uid}/delete", json={"confirm_user_id": confirm, "reason": reason},
        )
        assert result.status_code == expected
    assert rt.delete_volume_calls == []


async def test_volume_delete_and_audit_survival(storage_admin, database: Database) -> None:
    app, rt, client = storage_admin
    await app.state.volume_store.record_error("u-orphan", volume_name("u-orphan"), "offline", scanned_at=START)
    assert "u-orphan" in await app.state.volume_store.list_all()
    # Compliant delete succeeds, clears cache row, and writes permanent audit row.
    ok = await client.post(
        "/api/admin/volumes/u-orphan/delete",
        json={"confirm_user_id": "u-orphan", "reason": "离职清理"},
    )
    assert ok.status_code == 200
    assert rt.delete_volume_calls == ["u-orphan"]
    assert "u-orphan" not in await app.state.volume_store.list_all()

    # Age the audit row beyond retention and prune(): volume.delete MUST survive!
    audit: AuditStore = app.state.audit
    async with database.session_factory() as session:
        rows = (await session.scalars(
            select(AuditLog)
        )).all()
        for row in rows:
            row.created_at = to_naive_utc(START - timedelta(days=90))
        await session.commit()
    await audit.prune(before=START - timedelta(days=30))
    remaining = await audit.recent(limit=20)
    assert [r.action for r in remaining] == ["volume.delete", "volume.delete.requested"]
    assert remaining[0].detail == remaining[1].detail
    assert all(r.target == "u-orphan" and "reason=离职清理" in r.detail for r in remaining)


async def test_admin_ops_controls(storage_admin) -> None:
    _, _, client = storage_admin
    # Admin console HTML exposes Layer 13a controls without HTML sinks or polling.
    page = await client.get("/admin", headers={"accept": "text/html"})
    assert page.status_code == 200
    for marker in (
        "容器与运维",
        'id="disk-alert"',
        'id="storage-panel"',
        'id="log-dialog"',
        'id="delete-volume-dialog"',
        'id="p-notice-sleep"',
        'id="c-role-sleep"',
    ):
        assert marker in page.text


@pytest.mark.parametrize("fault", ["intent", "result", "cache", "backend"])
async def test_volume_delete_failure_boundaries(storage_admin, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    app, rt, client = storage_admin
    uid = "u-orphan"
    audit = app.state.audit
    record = audit.record

    async def fail_selectively(**kwargs: Any) -> None:
        if kwargs["action"] == {"intent": "volume.delete.requested", "result": "volume.delete"}.get(fault):
            raise RuntimeError("database offline")
        await record(**kwargs)

    monkeypatch.setattr(audit, "record", fail_selectively)
    cache = AsyncMock(side_effect=RuntimeError("cache offline") if fault == "cache" else None)
    monkeypatch.setattr(app.state.volume_store, "delete", cache)
    if fault == "backend":
        monkeypatch.setattr(rt, "delete_volume", AsyncMock(side_effect=ContainerShellExistsError(uid)))
    res = await client.post(
        f"/api/admin/volumes/{uid}/delete", json={"confirm_user_id": uid, "reason": "test"}
    )
    actions = [r.action for r in await audit.recent(target=uid)]
    assert res.status_code == {"intent": 503, "result": 500, "cache": 200, "backend": 409}[fault]
    assert actions == {
        "intent": [],
        "result": ["volume.delete.requested"],
        "cache": ["volume.delete", "volume.delete.requested"],
        "backend": ["volume.delete.failed", "volume.delete.requested"],
    }[fault]
    deleted = fault in {"cache", "result"}
    assert (uid not in rt.volumes) == deleted
    assert cache.await_count == int(deleted)
    if fault == "result":
        assert res.json()["status"] == "deleted"
        assert "请勿重试" in res.json()["detail"]


@pytest.mark.parametrize("error", [BackendError("offline"), NotImplementedError(), RuntimeError("fail")])
async def test_volume_scan_releases_busy_state_on_list_error(error: Exception) -> None:
    runtime = AsyncMock()
    runtime.list_managed_volumes.side_effect = [error, []]
    store = AsyncMock()
    store.latest_scanned_at.return_value = None
    cfg = Settings(cookie_secure=True, _env_file=None)
    scanner = VolumeScanner(runtime, store, cfg, image_resolver=lambda: IMAGE)
    await scanner._guarded_scan()
    assert not scanner.scanning
    try:
        results = await asyncio.gather(scanner.trigger_manual_scan(), scanner.trigger_manual_scan())
        assert sum(started for started, _, _ in results) == 1
        await scanner._manual_task
        assert runtime.list_managed_volumes.await_count == 2
        assert not scanner.scanning
    finally:
        await scanner.aclose()


def test_static_js_remains_free_of_html_sinks_and_polling() -> None:
    static_dir = GATEWAY_DIR / "app" / "static"
    for path in static_dir.glob("*.js"):
        source = path.read_text(encoding="utf-8")
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write", "eval("):
            assert sink not in source, f"{path.name} contains forbidden {sink}"
    assert "setInterval" not in (static_dir / "admin.js").read_text(encoding="utf-8")
