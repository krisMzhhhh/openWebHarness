"""Layer-9 live test against a real engine and the locked DSH image (opt-in).

Not part of the default run: it starts real containers from the locked image and
drives real DSH turns. Enable with ``OPENHARNESS_LIVE_DOCKER=1``; it skips
itself when the engine or the image is absent::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_layer9_live.py -s -v

过关标准: the run ledger follows what the engine really did; a full house sleeps
the oldest idle container for the newcomer and never one that is busy — busy
here is a real DSH turn in flight, read through the gateway's own
``session/list`` probe; a changed preset replaces the shell and the employee's
own files survive in the personal volume. The Phase-1 database upgrade needs no
engine and is covered by ``test_layer9_base_v2.py``.
Everything it creates is named ``l9live-*`` and removed afterwards.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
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
import yaml
from docker.errors import DockerException, ImageNotFound, NotFound
from sqlalchemy import select

from app.audit import AuditStore
from app.config import Settings
from app.db.database import as_utc, create_database
from app.db.models import ContainerRun
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.presets.schemas import PERSONAL_VOLUME
from app.proxy.handshake import HandshakeManager
from app.runtime.activity import ActivityTracker, SessionProbe
from app.runtime.base import (
    MANAGED_BY,
    PRESET_HASH_LABEL,
    USER_LABEL,
    CapacityError,
    Endpoint,
    InMemoryStateStore,
    container_name,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend
from app.runtime.duration import RunDurationStore
from app.runtime.reaper import Reaper
from tests.test_docker_backend_live import IMAGE, _exec, _is_ours

pytestmark = pytest.mark.skipif(
    not os.environ.get("OPENHARNESS_LIVE_DOCKER"),
    reason="starts real containers; set OPENHARNESS_LIVE_DOCKER=1 to run",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ALICE, BOB, CAROL, DAVE = "l9live-a", "l9live-b", "l9live-c", "l9live-d"
USERS = (ALICE, BOB, CAROL, DAVE)
SUBKEY = "sk-live-test-dummy"
SESSION_CWD = "/home/node/.dsh/workspace"
TURN_MARKER = "OWH_L9LIVE_"
# Where an employee's own things live: inside the personal volume, never in the shell.
PERSONAL_SKILL = "/home/node/.dsh/skills/l9live-personal/SKILL.md"
PERSONAL_MCP = "/home/node/.dsh/profiles/web/cordis.patch.yml"
PERSONAL_MCP_TEXT = json.dumps(
    [
        {
            "id": "mcp-manager",
            "config": {
                "servers": {"personal-notes": {"transport": "streamable-http", "url": "http://127.0.0.1:9/mcp"}}
            },
        }
    ]
)


def _load_probes() -> Any:
    """``scripts/`` is outside every package, so load the probe suite by path (as ``test_kb_tooling`` does)."""
    path = REPO_ROOT / "scripts" / "verify_v2_contracts.py"
    spec = importlib.util.spec_from_file_location("owh_verify_v2_contracts", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probes = _load_probes()


class _StubLlm(probes.LlmStub):
    """The probe suite's OpenAI-compatible stub, plus a ``slow`` mode.

    ``slow`` makes each streaming request answer for ``hold`` seconds: a turn
    that is genuinely in flight for as long as the test needs one to be.
    """

    hold = 0.0

    def respond(self, handler: Any, record: dict, body: dict) -> None:  # type: ignore[override]
        if self.mode != "slow" or body.get("stream") is False:
            return super().respond(handler, record, body)
        chunk = probes._chat_chunk
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True
        pieces = [chunk({"content": "…" if index == 0 else ""}) for index in range(int(self.hold / 0.25))]
        pieces += [
            chunk({"content": f"OWH-SLOW-{record['seq']}"}),
            chunk({}, "stop"),
            chunk({}, usage=dict(probes.LLM_USAGE)),
        ]
        for piece in pieces:
            handler.wfile.write(f"data: {json.dumps(piece, ensure_ascii=False)}\n\n".encode("utf-8"))
            handler.wfile.flush()
            time.sleep(0.25)
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()


class _Clock:
    """The gateway's clock: real time, which a test may additionally move forward."""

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
    presets: Path  # the real role preset directory
    spec: Any  # rendered from it


@dataclass
class Gateway:
    """One gateway process's worth of objects over the real engine and a real SQLite ledger."""

    backend: DockerBackend
    store: InMemoryStateStore
    duration: RunDurationStore
    tracker: ActivityTracker
    reaper: Reaper
    handshake: HandshakeManager
    handshake_http: httpx.AsyncClient
    db: Any
    clock: _Clock
    _closed: bool = field(default=False, repr=False)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.reaper.aclose()
        await self.handshake_http.aclose()
        await self.backend.aclose()
        await self.db.dispose()


def _cleanup(client: docker.DockerClient) -> None:
    """Remove only what this module names: its own containers and volumes."""
    for user_id in USERS:
        try:
            container = client.containers.get(container_name(user_id))
            if _is_ours(container, user_id):
                container.remove(force=True, v=True)
        except NotFound:
            pass
        try:
            volume = client.volumes.get(volume_name(user_id))
            if (volume.attrs.get("Labels") or {}).get("managed-by") == MANAGED_BY:
                volume.remove(force=True)
        except NotFound:
            pass


def _has_container(live: LiveRig, user_id: str) -> bool:
    try:
        live.client.containers.get(container_name(user_id))
    except NotFound:
        return False
    return True


def _state(live: LiveRig, user_id: str) -> str:
    return live.client.containers.get(container_name(user_id)).attrs["State"]["Status"]


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveRig]:
    client = docker.from_env(timeout=30)
    try:
        client.ping()
    except DockerException as exc:
        pytest.skip(f"Docker engine unreachable: {exc}")
    try:
        client.images.get(IMAGE)
    except ImageNotFound:
        pytest.skip(f"{IMAGE} is not built (see docker/dsh/Dockerfile)")
    presets = REPO_ROOT / "data" / "presets"
    if not (presets / "default" / "preset.yaml").is_file():
        pytest.skip("data/presets/default/preset.yaml is missing")
    # Same leak guard as the layer-4 live test: a shell is removed with v=False in
    # production, so every volume the image declares must be one the backend mounts.
    declared = set(client.images.get(IMAGE).attrs["Config"].get("Volumes") or {})
    uncovered = declared - {PERSONAL_VOLUME}
    assert not uncovered, f"{IMAGE} declares volumes {sorted(uncovered)} that no mount covers"
    workdir = tmp_path_factory.mktemp("l9-live")
    spec = PresetInjector(PresetManager(presets), workdir / "rendered").render("default")
    _cleanup(client)
    yield LiveRig(client=client, workdir=workdir, presets=presets, spec=spec)
    _cleanup(client)
    client.close()


@pytest.fixture(autouse=True)
def _fresh_shells(live: LiveRig) -> Iterator[None]:
    """One test's shells must not outlive it.

    ``ensure_running`` reuses a running shell as it is, old patch and all; a new
    preset is picked up on the next wake. So a shell another test left running
    would quietly answer with that test's preset.
    """
    yield
    _cleanup(live.client)


async def _gateway(live: LiveRig, db_path: Path, **overrides: Any) -> Gateway:
    """Assemble what ``create_app`` assembles, minus FastAPI: ledger, tracker and reaper over one engine."""
    values: dict[str, Any] = {
        "data_dir": live.workdir,
        "allow_insecure_cookies": True,
        "container_start_timeout_seconds": 120,
        "_env_file": None,
    }
    values.update(overrides)
    settings = Settings(**values)
    clock = _Clock()
    db = create_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    await db.migrate()
    store = InMemoryStateStore(clock=clock)
    handshake_http = httpx.AsyncClient(trust_env=False, follow_redirects=False)
    backend = DockerBackend(settings, secrets=lambda _name: SUBKEY)
    handshake = HandshakeManager(backend, handshake_http)
    tracker = ActivityTracker(store, SessionProbe(handshake), clock=clock)
    duration = RunDurationStore(db, clock=clock)
    audit = AuditStore(db)
    backend.attach_evictor(tracker, audit=audit, duration=duration)
    reaper = Reaper(backend, tracker, settings, audit=audit, duration=duration)
    return Gateway(
        backend=backend,
        store=store,
        duration=duration,
        tracker=tracker,
        reaper=reaper,
        handshake=handshake,
        handshake_http=handshake_http,
        db=db,
        clock=clock,
    )


async def _shell(gateway: Gateway, user_id: str) -> Any:
    [shell] = [item for item in await gateway.backend.list_managed() if item.user_id == user_id]
    return shell


async def _rows(gateway: Gateway, user_id: str) -> list[ContainerRun]:
    async with gateway.db.session_factory() as session:
        return list(
            (
                await session.scalars(
                    select(ContainerRun).where(ContainerRun.user_id == user_id).order_by(ContainerRun.id)
                )
            ).all()
        )


def _copy_preset(target: Path, live: LiveRig, *, base_url: str | None = None, mcp_servers: Any = None) -> Path:
    """A private copy of the real role preset, so a test may repoint or change it."""
    shutil.copytree(live.presets / "default", target / "default")
    path = target / "default" / "preset.yaml"
    preset = yaml.safe_load(path.read_text(encoding="utf-8"))
    if base_url is not None:
        preset["llm"]["base_url"] = base_url
    if mcp_servers is not None:
        preset["mcp_servers"] = mcp_servers
    path.write_text(yaml.safe_dump(preset, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return target


# --- talking to DSH the way the gateway's own probe does ------------------------


async def _rpc(
    http: httpx.AsyncClient, port: int, cookie: str, method: str, args: dict, timeout: float = 60.0
) -> Any:
    authority = f"127.0.0.1:{port}"
    body = {
        "type": "client-request",
        "rpcId": f"l9live-{uuid4().hex[:10]}",
        "method": method,
        "payload": {"args": args},
    }
    response = await http.post(
        f"http://127.0.0.1:{port}/api/{method}",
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


async def _session_running(http: httpx.AsyncClient, session: tuple[int, str, str]) -> bool | None:
    """``running`` as ``session/list`` reports it for one session: what idle checks read."""
    port, cookie, session_id = session
    value = _value(await _rpc(http, port, cookie, "session/list", {"_request": {}}))
    items = value.get("items") if isinstance(value, dict) else None
    hit = next((item for item in items or [] if item.get("sessionId") == session_id), None)
    return hit.get("running") if hit else None


async def _open_session(
    gateway: Gateway, http: httpx.AsyncClient, user_id: str, endpoint: Endpoint
) -> tuple[int, str, str]:
    """Open a session for ``user_id`` through the gateway's own handshake with DSH."""
    cookie = await gateway.handshake.get_cookie(user_id, endpoint, endpoint.authority, "http")
    created = _value(
        await _rpc(http, endpoint.port, cookie, "session/create", {"request": {"cwd": SESSION_CWD}})
    )
    assert isinstance(created, dict) and created.get("sessionId"), created
    return endpoint.port, cookie, str(created["sessionId"])


async def _queue_prompt(http: httpx.AsyncClient, session: tuple[int, str, str], user_id: str) -> None:
    """Queue one prompt on an open session: the agent picks it up on its own."""
    port, cookie, session_id = session
    ack = _value(
        await _rpc(
            http,
            port,
            cookie,
            "session/prompt",
            {
                "request": {
                    "requestId": uuid4().hex,
                    "sessionId": session_id,
                    "mode": "queue",
                    "content": [{"type": "text", "text": f"{_marker(user_id)} 请照做。"}],
                }
            },
        )
    )
    assert isinstance(ack, dict) and ack.get("accepted") is True, ack


async def _await_running(
    http: httpx.AsyncClient, sessions: dict[str, tuple[int, str, str]], running: bool, timeout: float
) -> dict[str, Any]:
    """Wait until every session reports ``running``; returns the last answer seen per user."""
    deadline = time.monotonic() + timeout
    seen: dict[str, Any] = {}
    while True:
        for user_id, session in sessions.items():
            seen[user_id] = await _session_running(http, session)
        if all(answer is running for answer in seen.values()):
            return seen
        if time.monotonic() >= deadline:
            return seen
        await asyncio.sleep(0.25)


def _marker(user_id: str) -> str:
    """A prompt marker per user, in the shape the stub's transcript scan picks up."""
    return f"{TURN_MARKER}{user_id.upper().replace('-', '_')}"


def _turns_answered(stub: _StubLlm, user_id: str) -> list[dict]:
    """Agent-loop requests whose transcript carries this user's prompt.

    DSH appends its own last user message (a time sample) before each step, so
    the prompt is matched through the transcript markers, not ``last_user_text``;
    title generation carries the same markers but no tools.
    """
    return [
        record
        for record in stub.requests
        if record["tool_count"] > 0 and _marker(user_id) in record["markers"]
    ]


# --- the run ledger follows the engine ------------------------------------------


async def test_run_ledger_opens_and_closes_on_the_engines_own_timestamps(
    live: LiveRig, tmp_path: Path
) -> None:
    gateway = await _gateway(live, tmp_path / "ledger.db")
    restarted: Gateway | None = None
    try:
        await gateway.backend.ensure_running(ALICE, role="default", spec=live.spec)
        await gateway.reaper.sweep()
        ledger = await gateway.duration.summary_for_user(ALICE)
        shell = await _shell(gateway, ALICE)
        # The interval opens from the engine's StartedAt, not from when the gateway got around to it.
        assert ledger.run_count == 1 and ledger.current_run_started_at is not None
        assert shell.started_at is not None
        assert ledger.current_run_started_at == shell.started_at

        # Held for real seconds, then stopped by someone other than the gateway (operator, crash, OOM).
        await asyncio.sleep(3.0)
        live.client.containers.get(container_name(ALICE)).stop(timeout=10)
        assert (await gateway.reaper.sweep()).errors == 0
        [row] = await _rows(gateway, ALICE)
        shell = await _shell(gateway, ALICE)
        assert shell.finished_at is not None
        assert row.stop_reason == "reconcile" and row.stopped_at is not None
        assert as_utc(row.stopped_at) == shell.finished_at
        lived = (shell.finished_at - shell.started_at).total_seconds()
        assert 2.5 <= lived <= 120, lived
        closed = await gateway.duration.summary_for_user(ALICE)
        assert closed.current_run_started_at is None and closed.run_count == 1
        assert closed.total_run_seconds == int(lived)

        # Wake on the same shell: a second interval. A restarted gateway then aligns with the
        # engine instead of opening a third one or closing a container that is running.
        await gateway.backend.ensure_running(ALICE, role="default", spec=live.spec)
        await gateway.reaper.sweep()
        assert (await gateway.duration.summary_for_user(ALICE)).run_count == 2
        await gateway.aclose()
        restarted = await _gateway(live, tmp_path / "ledger.db")
        assert await restarted.reaper.reconcile() == 1
        after = await restarted.duration.summary_for_user(ALICE)
        assert after.run_count == 2 and after.current_run_started_at is not None
        assert len(await _rows(restarted, ALICE)) == 2
        assert _state(live, ALICE) == "running"
        print(
            f"\n[live] ledger: first shell lived {lived:.1f}s per the engine; restart reconcile "
            f"kept {after.run_count} intervals with one open"
        )
    finally:
        await gateway.aclose()
        if restarted is not None:
            await restarted.aclose()


# --- a full house ----------------------------------------------------------------


async def test_full_house_sleeps_the_oldest_idle_container_and_refuses_when_all_busy(
    live: LiveRig, tmp_path: Path
) -> None:
    gateway = await _gateway(live, tmp_path / "lru.db", max_running_containers=2)
    try:
        # As in production: a pass of the reaper opens each run interval once the shell is up.
        await gateway.backend.ensure_running(ALICE, role="default", spec=live.spec)
        await gateway.reaper.sweep()
        await gateway.store.touch(ALICE)
        await gateway.backend.ensure_running(BOB, role="default", spec=live.spec)
        await gateway.reaper.sweep()
        await gateway.store.touch(BOB)
        _exec(live.client, ALICE, "sh", "-c", f"echo kept > {SESSION_CWD}/kept.txt")

        # Full at 2/2: the newcomer's launch sleeps the oldest idle container and nobody else.
        started = time.monotonic()
        await gateway.backend.ensure_running(CAROL, role="default", spec=live.spec)
        newcomer = time.monotonic() - started
        assert gateway.backend.lru_evictions_total == 1
        assert _state(live, ALICE) == "exited"
        assert _state(live, BOB) == "running" and _state(live, CAROL) == "running"
        assert live.client.volumes.get(volume_name(ALICE)).name == volume_name(ALICE)
        [alice_row] = await _rows(gateway, ALICE)
        assert alice_row.stop_reason == "lru_evict" and alice_row.stopped_at is not None
        entries = await AuditStore(gateway.db).recent(limit=10)
        assert any(
            e.action == "container.stop" and e.target == ALICE and "reason=lru_evict" in (e.detail or "")
            for e in entries
        )

        # Requests in flight make every candidate untouchable: an honest refusal, nothing slept.
        assert gateway.store.try_acquire(BOB) and gateway.store.try_acquire(CAROL)
        with pytest.raises(CapacityError):
            await gateway.backend.ensure_running(DAVE, role="default", spec=live.spec)
        gateway.store.release(BOB)
        gateway.store.release(CAROL)
        assert gateway.backend.lru_evictions_total == 1
        assert _state(live, BOB) == "running" and _state(live, CAROL) == "running"
        assert not _has_container(live, DAVE)

        # The slept user comes back to their data once there is room.
        await gateway.backend.stop(CAROL)
        await gateway.backend.ensure_running(ALICE, role="default", spec=live.spec)
        assert _exec(live.client, ALICE, "cat", f"{SESSION_CWD}/kept.txt") == b"kept"
        print(f"\n[live] full house: oldest idle container slept for the newcomer ({newcomer:.1f}s), volume intact")
    finally:
        await gateway.aclose()


# --- busy means a real DSH turn in flight ---------------------------------------


async def test_a_container_mid_turn_is_never_the_one_slept(
    live: LiveRig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.runtime.docker_backend")
    stub = _StubLlm("127.0.0.1")
    stub.start()
    gateway: Gateway | None = None
    try:
        presets = _copy_preset(
            tmp_path / "presets",
            live,
            base_url=f"http://host.docker.internal:{stub.port}/v1",
            mcp_servers=[],
        )
        gateway = await _gateway(live, tmp_path / "busy.db", max_running_containers=2, presets_dir=presets)
        spec = PresetInjector(PresetManager(presets), tmp_path / "rendered").render("default")
        async with httpx.AsyncClient(trust_env=False) as http:
            sessions: dict[str, tuple[int, str, str]] = {}
            for user_id in (ALICE, BOB):
                endpoint = await gateway.backend.ensure_running(user_id, role="default", spec=spec)
                await gateway.store.touch(user_id)
                sessions[user_id] = await _open_session(gateway, http, user_id, endpoint)

            # Both models answer slowly from here on, so both turns are in flight at once.
            stub.reset("slow")
            stub.hold = 20.0
            for user_id, session in sessions.items():
                await _queue_prompt(http, session, user_id)
            running = await _await_running(http, sessions, running=True, timeout=15.0)
            assert running == {ALICE: True, BOB: True}, (
                f"session/list while a turn streams: {running}"
            )

            # Full house, both busy: neither rule may sleep anyone, so the newcomer is refused.
            with pytest.raises(CapacityError):
                await gateway.backend.ensure_running(CAROL, role="default", spec=live.spec)
            gateway.clock.advance(minutes=31)
            report = await gateway.reaper.sweep()
            gateway.clock.advance(minutes=-31)
            assert report.stopped == [] and report.skipped == 2 and report.errors == 0, report
            assert gateway.backend.lru_evictions_total == 0
            assert _state(live, ALICE) == "running" and _state(live, BOB) == "running"
            finished = await _await_running(http, sessions, running=False, timeout=60.0)
            assert finished == {ALICE: False, BOB: False}, finished

            # One busy, one idle: only the idle one is slept for the newcomer, and the busy
            # turn still runs to its end.
            stub.reset("ok")
            sessions = {
                ALICE: await _open_session(gateway, http, ALICE, await gateway.backend.get_endpoint(ALICE))
            }
            stub.reset("slow")
            stub.hold = 25.0
            await _queue_prompt(http, sessions[ALICE], ALICE)
            assert await _await_running(http, sessions, running=True, timeout=15.0) == {ALICE: True}
            await gateway.backend.ensure_running(CAROL, role="default", spec=live.spec)
            still = await _session_running(http, sessions[ALICE])
            after = await _await_running(http, sessions, running=False, timeout=90.0)
        assert after == {ALICE: False}, after
        assert gateway.backend.lru_evictions_total == 1
        assert _state(live, BOB) == "exited"
        assert _state(live, ALICE) == "running" and _state(live, CAROL) == "running"
        assert f"lru skipped container user={ALICE}: busy" in caplog.text
        answered = _turns_answered(stub, ALICE) + _turns_answered(stub, BOB)
        seen = [(record["seq"], record["tool_count"], record["markers"]) for record in stub.requests]
        assert len(_turns_answered(stub, BOB)) >= 1 and len(_turns_answered(stub, ALICE)) >= 2, seen
        assert not [record for record in answered if record.get("client_disconnected")], "a turn was cut off"
        print(
            f"\n[live] session/list said running=True for {running} while turns streamed "
            f"(hold 20s/25s); both-busy house refused the newcomer and the idle reaper skipped both; "
            f"one-busy house slept only bob (alice still running at launch end: {still})"
        )
    finally:
        if gateway is not None:
            await gateway.aclose()
        stub.stop()


# --- preset_hash change ---------------------------------------------------------


async def test_preset_change_replaces_the_shell_and_personal_files_survive(
    live: LiveRig, tmp_path: Path
) -> None:
    presets = _copy_preset(tmp_path / "presets", live)
    gateway = await _gateway(live, tmp_path / "preset.db", presets_dir=presets)
    try:
        injector = PresetInjector(PresetManager(presets), tmp_path / "rendered")
        first = injector.render("default")
        await gateway.backend.ensure_running(ALICE, role="default", spec=first)
        first_shell = live.client.containers.get(container_name(ALICE))

        # What the employee built for themselves, inside the personal volume.
        _exec(
            live.client,
            ALICE,
            "sh",
            "-c",
            f"mkdir -p {SESSION_CWD} $(dirname {PERSONAL_SKILL}) $(dirname {PERSONAL_MCP}) "
            f"&& echo '# my own skill' > {PERSONAL_SKILL} "
            f"&& printf '%s\\n' '{PERSONAL_MCP_TEXT}' > {PERSONAL_MCP}",
        )

        # The operator publishes a new version of the role: another platform MCP server, a new name.
        path = presets / "default" / "preset.yaml"
        preset = yaml.safe_load(path.read_text(encoding="utf-8"))
        preset["display_name"] = "Default v2"
        preset["mcp_servers"] = [
            {"name": "corp-kb", "transport": "streamable-http", "url": "http://127.0.0.1:9/mcp"}
        ]
        path.write_text(yaml.safe_dump(preset, sort_keys=False, allow_unicode=True), encoding="utf-8")

        # A running shell is left alone, whatever the preset says now: the new version
        # waits for the next wake. Sleeping first is the idle reaper, a restart or the LRU.
        second = injector.render("default")
        assert second.preset_hash != first.preset_hash
        await gateway.backend.ensure_running(ALICE, role="default", spec=second)
        assert live.client.containers.get(container_name(ALICE)).id == first_shell.id
        await gateway.backend.stop(ALICE)
        endpoint = await gateway.backend.ensure_running(ALICE, role="default", spec=second)

        second_shell = live.client.containers.get(container_name(ALICE))
        assert second_shell.id != first_shell.id
        labels = second_shell.attrs["Config"]["Labels"]
        assert labels[PRESET_HASH_LABEL] == second.preset_hash and labels[USER_LABEL] == ALICE
        assert _exec(live.client, ALICE, "cat", PERSONAL_SKILL) == b"# my own skill"
        assert _exec(live.client, ALICE, "cat", PERSONAL_MCP).decode() == PERSONAL_MCP_TEXT

        # The new patch carries the platform row with its startup timeout and leaves
        # ``mcp-manager`` to the employee's personal layer, so the file above still counts.
        patch = Path(second.patch_path).read_text(encoding="utf-8")
        assert "id: mcp-platform-corp-kb" in patch
        assert "startupTimeoutMs: 4000" in patch
        assert "id: mcp-manager" not in patch
        assert await SessionProbe(gateway.handshake).probe(ALICE, endpoint) is True
        print("\n[live] preset change replaced the shell; personal skill and MCP row survived")
    finally:
        await gateway.aclose()
