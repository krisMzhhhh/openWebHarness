"""Layer-4 acceptance: ``DockerBackend`` against a fake engine (no Docker needed).

The fake speaks the slice of docker-py's client dialect the backend uses and
raises docker-py's real exception classes, so error translation is exercised
too. 过关标准: concurrent launches do not re-enter, only managed containers are
touched, and the newest launch token is the one that wins.
"""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import re
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import docker
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

import app.main as main_module
from app.auth.llm_tokens import parse_and_verify_llm_token
from app.config import LLM_TOKEN_ENV, Settings
from app.db.database import Database
from app.main import create_app
from app.presets.schemas import (
    PATCH_MOUNT,
    PERSONAL_VOLUME,
    SKILLS_MOUNT,
    ContainerLaunchSpec,
    MountSpec,
)
from app.runtime import docker_backend
from app.runtime.base import (
    CONTAINER_PORT,
    CREATED_AT_LABEL,
    LOG_TAIL_LINES,
    MANAGED_BY,
    MAX_IN_FLIGHT_PER_USER,
    PRESET_HASH_LABEL,
    ROLE_LABEL,
    SHELL_ID_LABEL,
    USER_LABEL,
    BackendError,
    CapacityError,
    ContainerExitedError,
    ContainerStillRunningError,
    DockerUnavailableError,
    Endpoint,
    ImageMissingError,
    InMemoryStateStore,
    LaunchTimeoutError,
    ManagedContainer,
    MissingSecretError,
    NotFoundError,
    RuntimeBackend,
    UnmanagedContainerError,
    container_name,
    is_user_id,
    user_prefix,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend, FaviconProbe, connect_docker
from app.runtime.docker_probe import DockerProbe, ping_docker
from app.runtime.k8s_backend import K8sBackend
from app.runtime.token_extractor import extract_launch_token
from tests._env_example import activated

GATEWAY_DIR = Path(__file__).resolve().parents[1]
IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
KEY_ENV = "OPENHARNESS_LLM_SUBKEY"
KEY = "sk-unit-test-subkey"
GATEWAY_SECRET = b"unit-test-gateway-secret-0123456789abcdef"
# Docker's "never started / never finished" timestamp.
_NEVER = "0001-01-01T00:00:00Z"
_CREATED_EPOCH = 1764900000


# --- a fake engine that speaks docker-py's client dialect ---------------------


class FakeVolume:
    def __init__(self, name: str, labels: dict[str, str] | None) -> None:
        self.name = name
        self.labels = labels or {}


class FakeImage:
    def __init__(self, image_id: str) -> None:
        self.id = image_id


class FakeContainer:
    def __init__(
        self,
        engine: FakeEngine,
        name: str,
        image: str,
        labels: dict[str, str],
        kwargs: dict[str, Any],
    ) -> None:
        self.engine = engine
        self.name = name
        # What the backend passed to ``containers.create``.
        self.kwargs = kwargs
        self.attrs: dict[str, Any] = {
            "Id": f"{engine.next_id():064x}",
            "Name": f"/{name}",
            "Created": _CREATED_EPOCH,
            # A shell pins the image id it was created from.
            "Image": engine.image_id,
            "Config": {"Image": image, "Labels": dict(labels)},
            "HostConfig": {"NetworkMode": kwargs.get("network", "default")},
            "State": {
                "Status": "created",
                "Running": False,
                "ExitCode": 0,
                "StartedAt": _NEVER,
                "FinishedAt": _NEVER,
            },
            "NetworkSettings": {"Ports": {}, "Networks": {}},
        }

    @property
    def status(self) -> str:
        return self.attrs["State"]["Status"]

    def start(self) -> None:
        self.engine.starts.append(self.name)
        self.attrs["State"].update(
            Status="running",
            Running=True,
            ExitCode=0,
            StartedAt="2026-12-05T08:00:00.000000000Z",
            FinishedAt=_NEVER,
        )
        network = self.kwargs.get("network")
        if network is not None:
            # Like the daemon: a fresh address on that network on every start.
            self.attrs["NetworkSettings"]["Networks"] = {
                network: {"IPAddress": self.engine.next_ip(), "NetworkID": self.engine.network_id}
            }
        if self.engine.on_start is not None:
            self.engine.on_start(self)

    def exit(self, code: int = 0, at: str = "2026-12-05T08:01:02.123456789Z") -> None:
        # A stopped container gives its address back but keeps its network.
        self.attrs["State"].update(Status="exited", Running=False, ExitCode=code, FinishedAt=at)
        networks = self.attrs["NetworkSettings"]["Networks"]
        self.attrs["NetworkSettings"]["Networks"] = {
            name: {"IPAddress": "", "NetworkID": entry.get("NetworkID")}
            for name, entry in networks.items()
        }

    def stop(self, timeout: int | None = None) -> None:
        self.engine.stops.append((self.name, timeout))
        if self.status == "running":
            self.exit(0)

    def remove(self, v: bool = False, link: bool = False, force: bool = False) -> None:
        self.engine.removals.append((self.name, v, force))
        if self.status == "running" and not force:
            raise docker.errors.APIError("cannot remove a running container")
        self.engine.store.pop(self.name, None)

    def logs(self, tail: Any = "all", stdout: bool = True, stderr: bool = True) -> bytes:
        lines = self.engine.logs_of[self.name]
        if tail != "all":
            lines = lines[-tail:]
        return ("\n".join(lines) + "\n").encode("utf-8")

    def exec_run(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("the backend must never exec into a container")


def _matches(labels: dict[str, str], selector: str) -> bool:
    key, separator, value = selector.partition("=")
    return key in labels if not separator else labels.get(key) == value


class FakeContainers:
    def __init__(self, engine: FakeEngine) -> None:
        self._engine = engine

    def create(self, image: str, **kwargs: Any) -> FakeContainer:
        with self._engine.call("containers.create"):
            name = kwargs["name"]
            if name in self._engine.store:
                raise docker.errors.APIError("Conflict. The container name is already in use")
            container = FakeContainer(self._engine, name, image, kwargs.get("labels") or {}, kwargs)
            self._engine.store[name] = container
            return container

    def get(self, name: str) -> FakeContainer:
        with self._engine.call("containers.get"):
            container = self._engine.store.get(name)
            if container is None:
                raise docker.errors.NotFound(f"no such container: {name}")
            return container

    def list(
        self, all: bool = False, filters: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[FakeContainer]:
        with self._engine.call("containers.list"):
            selectors = (filters or {}).get("label") or []
            if isinstance(selectors, str):
                selectors = [selectors]
            self._engine.list_filters.append({"all": all, "label": list(selectors)})
            # ``all`` shadows the builtin, as it does in docker-py's own signature.
            return [
                container
                for container in self._engine.store.values()
                if (all or container.status == "running")
                and builtins.all(
                    _matches(container.attrs["Config"]["Labels"], selector)
                    for selector in selectors
                )
            ]


class FakeVolumes:
    def __init__(self, engine: FakeEngine) -> None:
        self._engine = engine

    def get(self, name: str) -> FakeVolume:
        with self._engine.call("volumes.get"):
            volume = self._engine.volume_store.get(name)
            if volume is None:
                raise docker.errors.NotFound(f"no such volume: {name}")
            return volume

    def create(self, name: str | None = None, labels: dict[str, str] | None = None) -> FakeVolume:
        with self._engine.call("volumes.create"):
            return self._engine.volume_store.setdefault(name or "", FakeVolume(name, labels))

    def remove(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("the backend must never delete a volume")

    def prune(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("the backend must never prune volumes")


class FakeImages:
    def __init__(self, engine: FakeEngine) -> None:
        self._engine = engine

    def get(self, reference: str) -> FakeImage:
        with self._engine.call("images.get"):
            if reference != self._engine.image_ref:
                raise docker.errors.ImageNotFound(f"no such image: {reference}")
            return FakeImage(self._engine.image_id)


class FakeNetwork:
    def __init__(self, network_id: str) -> None:
        self.id = network_id


class FakeNetworks:
    def __init__(self, engine: FakeEngine) -> None:
        self._engine = engine

    def get(self, name: str) -> FakeNetwork:
        with self._engine.call("networks.get"):
            if name != self._engine.network_name:
                raise docker.errors.NotFound(f"network {name} not found")
            return FakeNetwork(self._engine.network_id)


class FakeEngine:
    """Stands in for ``docker.DockerClient``. Records every call and its thread."""

    def __init__(self, *, image_id: str = "sha256:image-1") -> None:
        self.store: dict[str, FakeContainer] = {}
        self.volume_store: dict[str, FakeVolume] = {}
        self.image_ref = IMAGE
        self.image_id = image_id
        # The one network the containers are created on; bringing a stack down
        # and up keeps the name and changes the id.
        self.network_name = "openharness"
        self.network_id = "net-1"
        self.images = FakeImages(self)
        self.networks = FakeNetworks(self)
        self.containers = FakeContainers(self)
        self.volumes = FakeVolumes(self)
        self.calls: list[tuple[str, str]] = []
        self.list_filters: list[dict[str, Any]] = []
        self.starts: list[str] = []
        self.stops: list[tuple[str, int | None]] = []
        self.removals: list[tuple[str, bool, bool]] = []
        self.logs_of: dict[str, list[str]] = {}
        self.hooks: dict[str, Callable[[], None]] = {}
        self.on_start: Callable[[FakeContainer], None] | None = None
        self.in_call = 0
        self.max_in_call = 0
        self.closed = 0
        self._counter = 0

    def next_ip(self) -> str:
        self._counter += 1
        return f"172.20.0.{self._counter}"

    def next_id(self) -> int:
        self._counter += 1
        return self._counter

    @contextmanager
    def call(self, operation: str):
        self.in_call += 1
        self.max_in_call = max(self.max_in_call, self.in_call)
        self.calls.append((operation, threading.current_thread().name))
        try:
            hook = self.hooks.get(operation)
            if hook is not None:
                hook()
            yield
        finally:
            self.in_call -= 1

    def close(self) -> None:
        self.closed += 1

    def count(self, operation: str) -> int:
        return sum(1 for name, _ in self.calls if name == operation)

    def operations(self) -> list[str]:
        return [name for name, _ in self.calls]

    def seed(
        self,
        name: str,
        *,
        labels: dict[str, str] | None = None,
        status: str = "running",
        network: str = "openharness",
    ) -> FakeContainer:
        """Put a container on the engine as if someone else had created it."""
        container = FakeContainer(self, name, IMAGE, labels or {}, {"network": network})
        if status == "running":
            container.start()
        elif status == "exited":
            container.exit(0)
        self.store[name] = container
        return container


# --- rig -----------------------------------------------------------------------


class FakeReadiness:
    """Test-controlled stand-in for ``GET /favicon.svg``: ready unless told otherwise.

    ``on_probe`` runs on each poll, so a test can make the container die while
    it is being waited on.
    """

    def __init__(self) -> None:
        self.ready = True
        self.calls = 0
        self.endpoints: list[Endpoint] = []
        self.on_probe: Callable[[], None] | None = None
        # Per-endpoint verdict when ``ready`` alone is too coarse.
        self.answer: Callable[[Endpoint], bool] | None = None

    async def __call__(self, endpoint: Endpoint) -> bool:
        self.calls += 1
        self.endpoints.append(endpoint)
        if self.on_probe is not None:
            self.on_probe()
        if self.answer is not None:
            return self.answer(endpoint)
        return self.ready


async def _noop_ping() -> None:
    return None


def make_spec(**overrides: Any) -> ContainerLaunchSpec:
    fields: dict[str, Any] = dict(
        image=IMAGE,
        env={"DSH_BUNDLED_SKILL_DIR": SKILLS_MOUNT},
        mounts=[
            MountSpec(source="/srv/presets/default/skills", target=SKILLS_MOUNT),
            MountSpec(source="/srv/out/default/cordis.patch.yml", target=PATCH_MOUNT),
        ],
        patch_yaml="- id: agent-default-model\n",
        patch_path="/srv/out/default/cordis.patch.yml",
        llm_api_key_env=KEY_ENV,
        llm_proxy_token_env=LLM_TOKEN_ENV,
    )
    fields.update(overrides)
    return ContainerLaunchSpec(**fields)


@dataclass
class Rig:
    backend: DockerBackend
    engine: FakeEngine
    readiness: FakeReadiness
    opened: list[float]

    async def launch(self, user_id: str = "alice", *, role: str = "default") -> Endpoint:
        return await self.backend.ensure_running(user_id, role=role, spec=make_spec())


def make_rig(
    tmp_path: Path,
    *,
    engine: FakeEngine | None = None,
    secrets: Callable[[str], str | None] | None = None,
    **settings: Any,
) -> Rig:
    engine = engine or FakeEngine()
    opened: list[float] = []
    readiness = FakeReadiness()

    def client_factory(timeout: float) -> FakeEngine:
        opened.append(timeout)
        return engine

    backend = DockerBackend(
        Settings(data_dir=tmp_path, allow_insecure_cookies=True, **settings),
        client_factory=client_factory,
        readiness=readiness,
        secrets=secrets or (lambda name: KEY if name == KEY_ENV else None),
        probe=_noop_ping,
        poll_interval=0.01,
        gateway_secret=GATEWAY_SECRET,
    )
    return Rig(backend=backend, engine=engine, readiness=readiness, opened=opened)


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def _hold() -> tuple[threading.Event, threading.Event, Callable[[], None]]:
    """A hook that parks the worker thread until released."""
    entered, release = threading.Event(), threading.Event()

    def hook() -> None:
        entered.set()
        release.wait(timeout=5)

    return entered, release, hook


# --- launching -----------------------------------------------------------------


async def test_launch_creates_one_hardened_labelled_container(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    endpoint = await rig.launch("alice")

    container = rig.engine.store["dsh-user-alice"]
    kwargs = container.kwargs
    assert kwargs["name"] == "dsh-user-alice"
    assert container.attrs["Config"]["Image"] == IMAGE
    environment = kwargs["environment"]
    assert set(environment) == {
        "DSH_BUNDLED_SKILL_DIR",
        LLM_TOKEN_ENV,
        "DSH_TELEMETRY_MODE",
        "DSH_TRUSTED_HOSTS",
    }
    assert environment["DSH_TRUSTED_HOSTS"] == "dsh-user-alice"
    # The real upstream key stays in the gateway: the container presents a
    # derived token that names this very shell.
    assert KEY not in json.dumps(environment)
    claims = parse_and_verify_llm_token(GATEWAY_SECRET, environment[LLM_TOKEN_ENV])
    assert claims is not None
    assert (claims.user_id, claims.role, claims.source_type, claims.shell_id) == (
        "alice",
        "default",
        "user",
        kwargs["labels"][SHELL_ID_LABEL],
    )
    # Preset mounts stay read-only; the personal volume is the only writable one.
    assert kwargs["volumes"] == {
        "/srv/presets/default/skills": {"bind": SKILLS_MOUNT, "mode": "ro"},
        "/srv/out/default/cordis.patch.yml": {"bind": PATCH_MOUNT, "mode": "ro"},
        "dsh-home-alice": {"bind": PERSONAL_VOLUME, "mode": "rw"},
    }
    labels = dict(kwargs["labels"])
    created_at = datetime.fromisoformat(labels.pop(CREATED_AT_LABEL))
    preset_hash = labels.pop(PRESET_HASH_LABEL)
    shell_id = labels.pop(SHELL_ID_LABEL)
    assert len(shell_id) == 32
    assert preset_hash == make_spec().preset_hash
    assert labels == {"managed-by": MANAGED_BY, USER_LABEL: "alice", ROLE_LABEL: "default"}
    assert abs(datetime.now(timezone.utc) - created_at) < timedelta(minutes=1)
    # Planned hard quotas and the ADR-003 hardening.
    assert kwargs["mem_limit"] == "2g"
    assert kwargs["nano_cpus"] == 2_000_000_000
    assert kwargs["pids_limit"] == 256
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["log_config"].type == "json-file"
    assert kwargs["log_config"].config == {"max-size": "10m", "max-file": "3"}
    # On the shared network, reached by name; no port is published.
    assert kwargs["network"] == "openharness"
    assert "ports" not in kwargs
    assert container.attrs["NetworkSettings"]["Ports"] == {}

    assert container.status == "running"
    assert endpoint == Endpoint(host="dsh-user-alice", port=CONTAINER_PORT)
    volume = rig.engine.volume_store["dsh-home-alice"]
    assert volume.labels == {"managed-by": MANAGED_BY, USER_LABEL: "alice"}
    # One client per docker call, and every one of them closed.
    assert len(rig.opened) == rig.engine.closed > 0
    assert rig.readiness.endpoints == [endpoint]


@pytest.mark.parametrize(
    "settings, public_url, trusted",
    [
        (
            {"public_origin": "https://portal.local:8443/"},
            "https://portal.local:8443/u/alice/",
            "portal.local:8443,dsh-user-alice",
        ),
        (
            {"public_origin": "https://portal.local"},
            "https://portal.local/u/alice/",
            "portal.local,dsh-user-alice",
        ),
        ({}, None, "dsh-user-alice"),
    ],
)
async def test_container_env_carries_public_url_and_trusted_hosts(
    tmp_path: Path, settings: dict[str, Any], public_url: str | None, trusted: str
) -> None:
    rig = make_rig(tmp_path, **settings)
    await rig.launch("alice")
    environment = rig.engine.store["dsh-user-alice"].kwargs["environment"]
    assert environment.get("DSH_PUBLIC_URL") == public_url
    assert environment["DSH_TRUSTED_HOSTS"] == trusted


async def test_containers_land_on_the_configured_network(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, docker_network="owh-unit")
    endpoint = await rig.launch("alice")
    container = rig.engine.store["dsh-user-alice"]
    kwargs = container.kwargs
    assert kwargs["network"] == "owh-unit"
    assert "ports" not in kwargs
    # The name is stable across restarts; the IP is not.
    assert endpoint == Endpoint(host="dsh-user-alice", port=CONTAINER_PORT)
    assert endpoint.base_url == "http://dsh-user-alice:3080"
    assert rig.readiness.endpoints == [endpoint]
    # The internal endpoints check a caller against the address the engine gave it.
    identity = await rig.backend.get_container_identity("alice")
    assert identity is not None
    assert (identity.ip_address, identity.role, identity.shell_id) == (
        container.attrs["NetworkSettings"]["Networks"]["owh-unit"]["IPAddress"],
        "default",
        kwargs["labels"][SHELL_ID_LABEL],
    )


async def test_a_missing_gateway_secret_fails_before_docker_is_touched(tmp_path: Path) -> None:
    """Without the secret there is no virtual token, so nothing safe can start."""
    engine = FakeEngine()
    backend = DockerBackend(
        Settings(data_dir=tmp_path, allow_insecure_cookies=True),
        client_factory=lambda _timeout: engine,
        readiness=FakeReadiness(),
        secrets=lambda name: KEY if name == KEY_ENV else None,
        probe=_noop_ping,
    )
    with pytest.raises(MissingSecretError, match="gateway secret"):
        await backend.ensure_running("alice", role="default", spec=make_spec())
    assert engine.calls == []


async def test_a_missing_llm_key_fails_before_docker_is_touched(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, secrets=lambda name: None)
    with pytest.raises(MissingSecretError) as caught:
        await rig.launch("alice")
    # The message names the variable, never a value.
    assert KEY_ENV in str(caught.value)
    assert rig.engine.calls == []


async def test_concurrent_ensure_running_launches_once(tmp_path: Path) -> None:
    """过关标准: 按用户创建锁防重入 — one container per user, however many callers."""
    rig = make_rig(tmp_path)
    entered, release, hold = _hold()
    rig.engine.hooks["containers.create"] = hold
    callers = [
        asyncio.create_task(rig.backend.ensure_running("alice", role="default", spec=make_spec()))
        for _ in range(6)
    ]
    await asyncio.to_thread(entered.wait, 5)
    assert not any(task.done() for task in callers)

    release.set()
    endpoints = await asyncio.gather(*callers)
    assert rig.engine.count("containers.create") == 1
    assert rig.engine.starts == ["dsh-user-alice"]
    assert len(set(endpoints)) == 1


async def test_a_cancelled_caller_does_not_abort_the_launch(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    entered, release, hold = _hold()
    rig.engine.hooks["containers.create"] = hold
    first = asyncio.create_task(rig.backend.ensure_running("alice", role="default", spec=make_spec()))
    await asyncio.to_thread(entered.wait, 5)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    # The launch outlives its caller; whoever comes next joins it.
    second = asyncio.create_task(rig.backend.ensure_running("alice", role="default", spec=make_spec()))
    await asyncio.sleep(0.02)
    release.set()
    endpoint = await asyncio.wait_for(second, 5)
    assert endpoint.host == "dsh-user-alice"
    assert rig.engine.count("containers.create") == 1
    assert rig.engine.store["dsh-user-alice"].status == "running"


async def test_a_running_container_is_reused_untouched(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    first = await rig.launch("alice")
    rig.engine.calls.clear()

    assert await rig.launch("alice") == first
    assert rig.engine.operations() == ["containers.get"]


async def test_a_running_container_that_is_not_ready_yet_is_waited_for(tmp_path: Path) -> None:
    """Running is not the same as ready: a gateway restart can land mid-boot."""
    rig = make_rig(tmp_path, container_start_timeout_seconds=1.0)
    await rig.launch("alice")
    rig.readiness.ready = False  # the container is up, DSH is still booting
    rig.backend.invalidate_ready("alice")
    assert await rig.backend.get_endpoint("alice") is not None
    assert await rig.backend.get_ready_endpoint("alice") is None

    pending = asyncio.create_task(rig.launch("alice"))
    await _wait_until(lambda: rig.readiness.calls >= 3)
    assert await rig.backend.get_ready_endpoint("alice") is None
    assert not pending.done()  # never handed out before DSH answers
    assert rig.engine.starts == ["dsh-user-alice"]  # and nothing was restarted

    rig.readiness.ready = True
    endpoint = await asyncio.wait_for(pending, 5)
    assert endpoint.host == "dsh-user-alice"
    assert await rig.backend.get_ready_endpoint("alice") == endpoint


async def test_a_running_container_that_dies_while_being_waited_for_reports_the_exit(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path, container_start_timeout_seconds=30)
    await rig.launch("alice")
    rig.readiness.ready = False

    def crash() -> None:
        rig.engine.store["dsh-user-alice"].exit(3)

    rig.readiness.on_probe = crash
    with pytest.raises(ContainerExitedError) as caught:
        await rig.launch("alice")
    assert caught.value.exit_code == 3


async def test_a_slow_boot_does_not_hold_up_other_users(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, container_start_timeout_seconds=5)
    rig.readiness.answer = lambda endpoint: False
    slow = asyncio.create_task(rig.backend.ensure_running("alice", role="default", spec=make_spec()))
    await _wait_until(lambda: rig.readiness.calls >= 1)
    alice = "dsh-user-alice"
    # Alice's DSH stays silent; everyone else answers at once.
    rig.readiness.answer = lambda endpoint: endpoint.host != alice

    bob = await asyncio.wait_for(rig.launch("bob"), 5)
    assert bob.host != alice
    assert not slow.done()

    rig.readiness.answer = None
    assert (await asyncio.wait_for(asyncio.shield(slow), 5)).host == alice


async def test_warm_wake_starts_the_stopped_shell_under_the_same_name(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    cold = await rig.launch("alice")
    await rig.backend.stop("alice")
    assert await rig.backend.get_endpoint("alice") is None
    rig.engine.calls.clear()
    rig.engine.starts.clear()

    warm = await rig.launch("alice")
    assert rig.engine.count("containers.create") == 0
    assert rig.engine.count("volumes.create") == 0
    assert rig.engine.starts == ["dsh-user-alice"]
    # Docker hands out a new address on every start; the name is what stays.
    assert warm == cold == Endpoint(host="dsh-user-alice", port=CONTAINER_PORT)


@pytest.mark.parametrize("drift", ["image-tag", "image-id", "role", "preset-hash"])
async def test_a_stopped_shell_that_drifted_is_replaced_and_the_volume_stays(
    tmp_path: Path, drift: str
) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    await rig.backend.stop("alice")
    old = rig.engine.store["dsh-user-alice"]
    spec, role = make_spec(), "default"
    if drift == "image-tag":
        spec = make_spec(image="openharness-dsh:dsh-v0.3.0")
        rig.engine.image_ref = spec.image
    elif drift == "image-id":
        rig.engine.image_id = "sha256:image-2"  # rebuilt under the same tag
    elif drift == "preset-hash":
        spec = make_spec(patch_yaml="- id: agent-default-model\n  config: {model: v2}\n")
    else:
        role = "developer"

    await rig.backend.ensure_running("alice", role=role, spec=spec)

    assert rig.engine.removals == [("dsh-user-alice", False, False)]
    new = rig.engine.store["dsh-user-alice"]
    assert new is not old
    assert new.status == "running"
    assert new.attrs["Config"]["Image"] == spec.image
    assert new.attrs["Config"]["Labels"][ROLE_LABEL] == role
    assert rig.engine.volume_store["dsh-home-alice"].labels[USER_LABEL] == "alice"
    # The volume from the first launch is re-attached, never recreated.
    assert rig.engine.count("volumes.create") == 1


async def test_a_running_container_keeps_serving_while_its_role_or_image_moves_on(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    first = await rig.launch("alice")
    rig.engine.image_id = "sha256:image-2"

    again = await rig.backend.ensure_running("alice", role="developer", spec=make_spec())
    assert again == first
    assert rig.engine.removals == []


async def test_waking_a_stopped_shell_needs_the_image_to_still_exist(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    await rig.backend.stop("alice")
    rig.engine.image_ref = "openharness-dsh:some-other-tag"  # the preset's image is gone

    with pytest.raises(ImageMissingError):
        await rig.launch("alice")
    assert rig.engine.starts == ["dsh-user-alice"]  # only the very first start
    assert rig.engine.removals == []


async def test_a_dead_shell_is_replaced(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    rig.engine.store["dsh-user-alice"].attrs["State"]["Status"] = "dead"

    await rig.launch("alice")

    assert rig.engine.removals == [("dsh-user-alice", False, False)]
    assert rig.engine.store["dsh-user-alice"].status == "running"


async def test_a_stopped_shell_on_a_network_that_was_rebuilt_is_replaced(tmp_path: Path) -> None:
    # Bringing the stack down and up keeps the network's name and changes its
    # id; the daemon then refuses to start a shell that still keeps the old one.
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    await rig.backend.stop("alice")
    old = rig.engine.store["dsh-user-alice"]
    rig.engine.network_id = "net-2"

    await rig.launch("alice")

    assert rig.engine.removals == [("dsh-user-alice", False, False)]
    new = rig.engine.store["dsh-user-alice"]
    assert new is not old
    assert new.status == "running"
    # The volume from the first launch is re-attached, never recreated.
    assert rig.engine.count("volumes.create") == 1


async def test_a_launch_on_a_network_that_is_gone_fails_and_leaves_the_shell_alone(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    await rig.backend.stop("alice")
    rig.engine.network_name = "somewhere-else"  # nobody rebuilt the network

    with pytest.raises(NotFoundError, match="not found"):
        await rig.launch("alice")
    assert rig.engine.starts == ["dsh-user-alice"]  # only the very first start
    assert rig.engine.removals == []


@pytest.mark.parametrize("state", ["paused", "restarting", "removing"])
async def test_containers_in_transient_states_are_left_alone(tmp_path: Path, state: str) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    rig.engine.store["dsh-user-alice"].attrs["State"]["Status"] = state

    with pytest.raises(BackendError, match="leaving it alone"):
        await rig.launch("alice")
    assert rig.engine.starts == ["dsh-user-alice"]
    assert rig.engine.removals == []


@pytest.mark.parametrize("network", ["openharness", "another-deployment"])
async def test_a_foreign_container_on_our_name_is_never_touched(tmp_path: Path, network: str) -> None:
    """A matching name requires both the management labels and our runtime network."""
    rig = make_rig(tmp_path)
    labels = {"owner": "someone-else"} if network == "openharness" else {
        "managed-by": MANAGED_BY, USER_LABEL: "alice"
    }
    foreign = rig.engine.seed("dsh-user-alice", labels=labels, network=network)
    rig.engine.calls.clear()
    rig.engine.starts.clear()

    with pytest.raises(UnmanagedContainerError):
        await rig.launch("alice")
    assert await rig.backend.get_endpoint("alice") is None
    assert await rig.backend.list_managed() == []
    for call in (
        rig.backend.stop("alice"),
        rig.backend.remove("alice"),
        rig.backend.read_tail_logs("alice"),
    ):
        with pytest.raises(UnmanagedContainerError):
            await call
    assert rig.engine.store["dsh-user-alice"] is foreign
    assert rig.engine.starts == []
    assert rig.engine.stops == []
    assert rig.engine.removals == []
    assert rig.engine.count("containers.create") == 0


async def test_capacity_counts_only_running_containers(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, max_running_containers=2)
    await rig.launch("alice")
    await rig.launch("bob")

    with pytest.raises(CapacityError):
        await rig.launch("carol")
    assert "dsh-user-carol" not in rig.engine.store

    await rig.backend.stop("alice")  # a stopped container gives its memory back
    await rig.launch("carol")
    assert rig.engine.store["dsh-user-carol"].status == "running"
    assert "dsh-home-carol" in rig.engine.volume_store


async def test_capacity_is_exact_when_several_users_launch_at_once(tmp_path: Path) -> None:
    """Without the creation gate every launcher would count the same free slots."""
    rig = make_rig(tmp_path, max_running_containers=2)
    rig.engine.hooks["containers.create"] = lambda: time.sleep(0.05)

    results = await asyncio.gather(
        *(
            rig.backend.ensure_running(user, role="default", spec=make_spec())
            for user in ("u1", "u2", "u3", "u4", "u5")
        ),
        return_exceptions=True,
    )

    launched = [item for item in results if isinstance(item, Endpoint)]
    assert len(launched) == 2
    assert all(isinstance(item, CapacityError) for item in results if item not in launched)
    assert rig.engine.count("containers.create") == 2


async def test_stop_waits_for_a_launch_that_is_still_in_flight(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    entered, release, hold = _hold()
    rig.engine.hooks["containers.create"] = hold
    launch = asyncio.create_task(rig.backend.ensure_running("alice", role="default", spec=make_spec()))
    await asyncio.to_thread(entered.wait, 5)

    stop = asyncio.create_task(rig.backend.stop("alice"))
    await asyncio.sleep(0.02)
    assert not stop.done()  # it waits rather than stopping a half-made container

    release.set()
    await asyncio.wait_for(launch, 5)
    await asyncio.wait_for(stop, 5)
    assert rig.engine.store["dsh-user-alice"].status == "exited"
    assert rig.engine.stops == [("dsh-user-alice", 10)]


async def test_a_stop_makes_readiness_answer_no_at_once_and_a_launch_waits_for_it(
    tmp_path: Path,
) -> None:
    """The reaper may stop a container at any moment; a request arriving then must not suffer."""
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    first = await rig.backend.get_ready_endpoint("alice")
    assert first is not None
    entered, release, hold = _hold()
    rig.engine.hooks["containers.get"] = hold  # parks the stop's inspect in its thread
    stop = asyncio.create_task(rig.backend.stop("alice"))
    await asyncio.to_thread(entered.wait, 5)

    # Not ready without asking the engine: nothing is proxied into a dying container.
    rig.engine.calls.clear()
    assert await rig.backend.get_ready_endpoint("alice") is None
    assert rig.engine.operations() == []

    # A launch that arrives now queues behind the stop, then wakes the same shell.
    relaunch = asyncio.create_task(
        rig.backend.ensure_running("alice", role="default", spec=make_spec())
    )
    await asyncio.sleep(0.02)
    assert not relaunch.done()
    release.set()
    again = await asyncio.wait_for(relaunch, 5)
    await asyncio.wait_for(stop, 5)
    assert rig.engine.store["dsh-user-alice"].status == "running"
    assert again == await rig.backend.get_ready_endpoint("alice")
    # Started a second time: it really went down and came back.
    assert rig.engine.starts == ["dsh-user-alice", "dsh-user-alice"]


async def test_overlapping_stops_keep_readiness_off_until_the_last_stop_ends(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    entered, release, hold = _hold()
    rig.engine.hooks["containers.get"] = hold
    stop1 = asyncio.create_task(rig.backend.stop("alice"))
    await asyncio.to_thread(entered.wait, 5)

    stop2 = asyncio.create_task(rig.backend.stop("alice"))
    await asyncio.sleep(0.02)
    stop2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop2

    # The cancelled second stop must not drop the gate while the first still runs.
    assert await rig.backend.get_ready_endpoint("alice") is None
    release.set()
    await asyncio.wait_for(stop1, 5)
    assert rig.engine.store["dsh-user-alice"].status == "exited"


async def test_readiness_probe_racing_a_stop_does_not_repopulate_ready_cache(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    rig.backend.invalidate_ready("alice")

    probe_entered = asyncio.Event()
    probe_release = asyncio.Event()

    async def slow_readiness(_endpoint: Endpoint) -> bool:
        probe_entered.set()
        await probe_release.wait()
        return True

    rig.backend._readiness = slow_readiness  # type: ignore[method-assign]
    check = asyncio.create_task(rig.backend.get_ready_endpoint("alice"))
    await asyncio.wait_for(probe_entered.wait(), 5)

    stop_entered, stop_release, hold = _hold()
    rig.engine.hooks["containers.get"] = hold
    stop = asyncio.create_task(rig.backend.stop("alice"))
    await asyncio.to_thread(stop_entered.wait, 5)

    probe_release.set()
    assert await asyncio.wait_for(check, 5) is None
    assert "alice" not in rig.backend._ready_cache
    stop_release.set()
    await asyncio.wait_for(stop, 5)


async def test_stale_readiness_probe_does_not_repopulate_cache_after_stop_completes(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    rig.backend.invalidate_ready("alice")

    probe_entered = asyncio.Event()
    probe_release = asyncio.Event()

    async def slow_readiness(_endpoint: Endpoint) -> bool:
        probe_entered.set()
        await probe_release.wait()
        return True

    rig.backend._readiness = slow_readiness  # type: ignore[method-assign]
    check = asyncio.create_task(rig.backend.get_ready_endpoint("alice"))
    await asyncio.wait_for(probe_entered.wait(), 5)

    await asyncio.wait_for(rig.backend.stop("alice"), 5)
    assert rig.backend._stopping == {}
    assert rig.engine.store["dsh-user-alice"].status == "exited"

    probe_release.set()
    assert await asyncio.wait_for(check, 5) is None
    assert "alice" not in rig.backend._ready_cache
    assert await rig.backend.get_ready_endpoint("alice") is None


# --- logs, stop, remove, listing ------------------------------------------------


async def test_read_tail_logs_is_capped_and_feeds_the_token_extractor(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    token = "tok-" + "s3cr3t-" * 5
    rig.engine.logs_of["dsh-user-alice"] = [f"line {n}" for n in range(2500)] + [
        "dsh web: http://localhost:3080/?token=stale",
        f"dsh web: http://localhost:3080/?token={token}",
    ]

    text = await rig.backend.read_tail_logs("alice")
    assert len(text.splitlines()) == LOG_TAIL_LINES
    assert extract_launch_token(text) == token
    assert (await rig.backend.read_tail_logs("alice", 5)).splitlines()[-1].endswith(token)
    # Asking for more than the window never yields more than the window.
    capped = await rig.backend.read_tail_logs("alice", 10_000)
    assert len(capped.splitlines()) == LOG_TAIL_LINES

    with pytest.raises(NotFoundError):
        await rig.backend.read_tail_logs("nobody")


async def test_stop_and_remove_keep_the_personal_volume(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    container = rig.engine.store["dsh-user-alice"]

    with pytest.raises(ContainerStillRunningError):
        await rig.backend.remove("alice")
    assert rig.engine.store["dsh-user-alice"] is container

    await rig.backend.stop("alice")
    assert container.status == "exited"
    assert await rig.backend.get_endpoint("alice") is None
    rig.engine.calls.clear()
    await rig.backend.stop("alice")  # already stopped: nothing to do
    assert rig.engine.operations() == ["containers.get"]

    await rig.backend.remove("alice")
    assert "dsh-user-alice" not in rig.engine.store
    # v=False: only the shell goes, the volume stays.
    assert rig.engine.removals == [("dsh-user-alice", False, False)]
    assert "dsh-home-alice" in rig.engine.volume_store
    assert await rig.backend.list_managed() == []
    await rig.backend.remove("alice")  # already gone: nothing to do
    assert len(rig.engine.removals) == 1

    # Coming back after a wipe: a fresh shell on the very same volume.
    await rig.launch("alice")
    assert rig.engine.count("volumes.create") == 0
    assert rig.engine.store["dsh-user-alice"] is not container


async def test_list_managed_reports_only_user_sandboxes(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    await rig.launch("alice")
    await rig.launch("bob")
    rig.engine.store["dsh-user-bob"].attrs["Mounts"] = [
        {"Destination": SKILLS_MOUNT, "Source": r"C:\data\presets\default\releases\v7\skills"}
    ]
    rig.engine.store["dsh-user-bob"].exit(137)
    rig.engine.seed("portal-nginx", labels={"managed-by": MANAGED_BY})  # infra carrying our label
    rig.engine.seed("dsh-user-carol", labels={"managed-by": MANAGED_BY})  # no user label
    rig.engine.seed(  # label names a different user than the container name
        "dsh-user-dave", labels={"managed-by": MANAGED_BY, USER_LABEL: "someone-else"}
    )
    rig.engine.seed(  # right labels, but not named like a user sandbox
        "renamed-shell", labels={"managed-by": MANAGED_BY, USER_LABEL: "erin"}
    )
    rig.engine.seed("dsh-user-frank", labels={"managed-by": "other-tool", USER_LABEL: "frank"})

    items = sorted(await rig.backend.list_managed(), key=lambda item: item.user_id)

    assert [item.user_id for item in items] == ["alice", "bob"]
    alice, bob = items
    assert alice.skills_release is None and bob.skills_release == "v7"
    assert isinstance(alice, ManagedContainer)
    assert (alice.name, alice.state, alice.running) == ("dsh-user-alice", "running", True)
    assert (alice.image, alice.role) == (IMAGE, "default")
    assert alice.created_at == datetime.fromtimestamp(_CREATED_EPOCH, timezone.utc)
    assert alice.finished_at is None  # Docker's zero time means "never finished"
    assert (bob.state, bob.running, bob.exit_code) == ("exited", False, 137)
    assert bob.finished_at == datetime(2026, 12, 5, 8, 1, 2, 123456, tzinfo=timezone.utc)
    # The engine is asked for our label only; the name check happens here.
    assert rig.engine.list_filters[-1] == {"all": True, "label": ["managed-by=openharness"]}


# --- failure modes --------------------------------------------------------------


async def test_a_crashing_container_fails_fast_with_its_exit_code(tmp_path: Path) -> None:
    """It dies while it is being waited on: DSH starts, then falls over."""
    rig = make_rig(tmp_path, container_start_timeout_seconds=30)
    rig.readiness.ready = False

    def crash() -> None:
        rig.engine.store["dsh-user-alice"].exit(1)

    rig.readiness.on_probe = crash
    started = time.monotonic()
    with pytest.raises(ContainerExitedError) as caught:
        await rig.backend.ensure_running("alice", role="default", spec=make_spec())

    assert caught.value.exit_code == 1
    assert time.monotonic() - started < 5  # nowhere near the 30 s startup timeout
    # Left in place for an operator to read with ``docker logs``; never wiped.
    assert rig.engine.store["dsh-user-alice"].status == "exited"
    assert rig.engine.removals == []


async def test_a_container_that_dies_before_it_is_ready_reports_the_exit(
    tmp_path: Path,
) -> None:
    """Dying inside ``start`` means no published port: the exit code still comes out."""
    rig = make_rig(tmp_path)
    rig.readiness.ready = False
    rig.engine.on_start = lambda container: container.exit(137)

    with pytest.raises(ContainerExitedError) as caught:
        await rig.backend.ensure_running("alice", role="default", spec=make_spec())

    assert caught.value.exit_code == 137
    assert rig.readiness.calls == 0  # nothing was ever there to probe
    assert rig.engine.removals == []


async def test_a_container_that_never_answers_times_out_and_is_left_running(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path, container_start_timeout_seconds=0.1)
    rig.readiness.ready = False

    with pytest.raises(LaunchTimeoutError):
        await rig.backend.ensure_running("alice", role="default", spec=make_spec())
    assert rig.engine.store["dsh-user-alice"].status == "running"
    assert rig.readiness.calls >= 2

    # The failure is not sticky: once DSH answers, the same container is reused.
    rig.readiness.ready = True
    assert (await rig.launch("alice")).host == "dsh-user-alice"
    assert rig.engine.starts == ["dsh-user-alice"]


@pytest.mark.parametrize(
    "raised, expected",
    [
        (docker.errors.NotFound("gone"), NotFoundError),
        (docker.errors.ImageNotFound("no such image"), ImageMissingError),
        (docker.errors.APIError("boom"), BackendError),
        (docker.errors.DockerException("pipe not found"), DockerUnavailableError),
        (ConnectionResetError("engine gone"), DockerUnavailableError),
    ],
)
async def test_docker_errors_reach_callers_as_backend_errors(
    tmp_path: Path, raised: Exception, expected: type[Exception]
) -> None:
    rig = make_rig(tmp_path)

    def hook() -> None:
        raise raised

    rig.engine.hooks["containers.get"] = hook
    with pytest.raises(expected) as caught:
        await rig.backend.read_tail_logs("alice")
    assert type(caught.value) is expected
    assert str(caught.value)
    assert rig.engine.closed == 1  # the client is closed even when the call fails


async def test_the_subkey_and_launch_token_never_reach_the_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = make_rig(tmp_path, container_start_timeout_seconds=0.05, max_running_containers=1)
    token = "tok-l0ng-s3cr3t-value"
    rig.engine.logs_of["dsh-user-alice"] = [
        "dsh web: listening on 172.17.0.2 over plain HTTP",
        f"dsh web: http://localhost:3080/?token={token}",
    ]
    await rig.launch("alice")
    await rig.backend.read_tail_logs("alice")
    with pytest.raises(CapacityError):
        await rig.launch("bob")
    await rig.backend.stop("alice")
    rig.readiness.ready = False
    with pytest.raises(LaunchTimeoutError):
        await rig.launch("alice")

    # The token really is in play ...
    assert extract_launch_token(await rig.backend.read_tail_logs("alice")) == token
    # ... and none of it, nor the subkey, was ever logged.
    assert KEY not in caplog.text
    assert token not in caplog.text
    assert caplog.text  # the failing launch did say something (without secrets)


@pytest.mark.parametrize(
    "user_id", ["", "Alice", "alice/", "../alice", "a" * 60, "-alice", "alice-"]
)
async def test_user_ids_that_are_not_dns_labels_are_rejected_before_docker(
    tmp_path: Path, user_id: str
) -> None:
    rig = make_rig(tmp_path)
    calls = [
        rig.backend.ensure_running(user_id, role="default", spec=make_spec()),
        rig.backend.get_endpoint(user_id),
        rig.backend.read_tail_logs(user_id),
        rig.backend.stop(user_id),
        rig.backend.remove(user_id),
    ]
    for call in calls:
        with pytest.raises(ValueError):
            await call
    assert rig.engine.calls == []


# --- event-loop hygiene ---------------------------------------------------------


async def test_docker_calls_run_off_the_event_loop_and_are_bounded(tmp_path: Path) -> None:
    """红线三: docker-py never runs on the loop, and at most ``docker_concurrency`` at once."""
    rig = make_rig(tmp_path, docker_concurrency=2)
    release = threading.Event()
    rig.engine.hooks["containers.get"] = lambda: release.wait(timeout=5)
    ticks: list[int] = []

    async def ticker() -> None:
        while True:
            ticks.append(1)
            await asyncio.sleep(0.005)

    ticker_task = asyncio.create_task(ticker())
    lookups = [asyncio.create_task(rig.backend.get_endpoint(user)) for user in map(str, range(6))]
    try:
        await _wait_until(lambda: rig.engine.in_call == 2)
        await asyncio.sleep(0.05)
        assert rig.engine.max_in_call == 2
        assert not any(task.done() for task in lookups)
        assert ticks  # the loop kept scheduling while the worker threads were parked
    finally:
        release.set()
        ticker_task.cancel()
        await asyncio.gather(ticker_task, return_exceptions=True)

    assert await asyncio.gather(*lookups) == [None] * 6
    loop_thread = threading.current_thread().name
    assert rig.engine.calls
    assert all(thread != loop_thread for _, thread in rig.engine.calls)


async def test_a_cancelled_caller_does_not_free_its_slot_before_the_thread_returns(
    tmp_path: Path,
) -> None:
    """超时只停止等待，不回收线程 — the slot must follow the thread, not the caller."""
    rig = make_rig(tmp_path, docker_concurrency=1)
    release = threading.Event()
    rig.engine.hooks["containers.get"] = lambda: release.wait(timeout=5)
    first = asyncio.create_task(rig.backend.get_endpoint("alice"))
    await _wait_until(lambda: rig.engine.in_call == 1)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(rig.backend.get_endpoint("bob"))
    await asyncio.sleep(0.05)
    assert rig.engine.count("containers.get") == 1  # bob is still queued behind alice's thread
    assert not second.done()

    release.set()
    assert await asyncio.wait_for(second, 5) is None
    assert rig.engine.count("containers.get") == 2


async def test_aclose_cancels_a_launch_that_is_still_in_flight(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    entered, release, hold = _hold()
    rig.engine.hooks["containers.create"] = hold
    caller = asyncio.create_task(rig.backend.ensure_running("alice", role="default", spec=make_spec()))
    await asyncio.to_thread(entered.wait, 5)
    release.set()  # let the thread return, so closing does not have to wait on it

    await rig.backend.aclose()
    with pytest.raises(asyncio.CancelledError):
        await caller


# --- main.py wiring --------------------------------------------------------------


class ProbeBackend(RuntimeBackend):
    """Smallest backend: only ``ping`` and ``aclose`` do anything."""

    def __init__(self) -> None:
        self.calls = 0
        self.fail = False
        self.closed = False

    async def ping(self) -> None:
        self.calls += 1
        if self.fail:
            raise DockerUnavailableError("engine down")

    async def aclose(self) -> None:
        self.closed = True

    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        raise AssertionError("not used by this test")

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        raise AssertionError("not used by this test")

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        raise AssertionError("not used by this test")

    async def read_tail_logs(self, user_id: str, lines: int = LOG_TAIL_LINES) -> str:
        raise AssertionError("not used by this test")

    async def stop(self, user_id: str) -> None:
        raise AssertionError("not used by this test")

    async def remove(self, user_id: str) -> None:
        raise AssertionError("not used by this test")

    async def list_managed(self) -> list[ManagedContainer]:
        raise AssertionError("not used by this test")


async def test_readyz_uses_the_backend_probe_and_the_lifespan_closes_the_backend(
    tmp_path: Path, database: Database
) -> None:
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    backend = ProbeBackend()
    app = create_app(settings, database=database, runtime=backend)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ok = await client.get("/readyz")
            assert ok.status_code == 200
            assert ok.json() == {"status": "ready", "checks": {"database": "ok", "docker": "ok"}}
            backend.fail = True
            bad = await client.get("/readyz")
            assert bad.status_code == 503
            assert bad.json()["checks"]["docker"] == "fail"
    assert app.state.runtime is backend
    assert backend.calls == 2
    assert backend.closed


async def test_an_explicit_docker_ping_wins_over_the_backend_probe(
    tmp_path: Path, database: Database
) -> None:
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True)

    async def explicit() -> None:
        raise RuntimeError("explicit ping wins")

    app = create_app(settings, database=database, runtime=ProbeBackend(), docker_ping=explicit)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ready = await client.get("/readyz")
    assert ready.json()["checks"] == {"database": "ok", "docker": "fail"}


async def test_ping_delegates_to_the_injected_probe(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    assert await rig.backend.ping() is None
    assert rig.engine.calls == []  # the probe is not one of the backend's docker jobs


class RecordingProbe:
    """Stands in for ``DockerProbe`` and remembers how it was built and used."""

    instances: list[RecordingProbe] = []

    def __init__(self, **kwargs: Any) -> None:
        self.seen: list[Any] = [kwargs]
        RecordingProbe.instances.append(self)

    async def __call__(self) -> None:
        self.seen.append("called")


async def test_default_probe_is_bounded_and_bound_to_docker_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RecordingProbe.instances.clear()
    monkeypatch.setattr(docker_backend, "DockerProbe", RecordingProbe)
    backend = DockerBackend(
        Settings(
            data_dir=tmp_path,
            allow_insecure_cookies=True,
            readyz_timeout_seconds=1.5,
            docker_host="tcp://docker-socket-proxy:2375",
        ),
        client_factory=lambda timeout: FakeEngine(),
        readiness=FakeReadiness(),
        secrets=lambda name: KEY,
    )
    await backend.ping()
    await backend.aclose()
    assert [probe.seen for probe in RecordingProbe.instances] == [
        [
            {"call_timeout": 1.5, "base_url": "tcp://docker-socket-proxy:2375"},
            "called",
        ]
    ]


async def test_readyz_default_probe_honours_docker_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database: Database
) -> None:
    monkeypatch.setattr(main_module, "DockerProbe", RecordingProbe)
    settings = Settings(
        data_dir=tmp_path,
        allow_insecure_cookies=True,
        readyz_timeout_seconds=3.0,
        docker_host="tcp://docker-socket-proxy:2375",
    )
    app = create_app(settings, database=database)
    probe = app.state.docker_ping
    assert isinstance(probe, RecordingProbe)
    assert probe.seen == [{"call_timeout": 3.0, "base_url": "tcp://docker-socket-proxy:2375"}]
    await probe()
    assert probe.seen[-1] == "called"


# --- docker_probe.py -------------------------------------------------------------


async def test_ping_docker_honours_an_explicit_docker_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class FakeClient:
        def ping(self) -> bool:
            seen["pinged"] = True
            return True

        def close(self) -> None:
            seen["closed"] = True

    def from_env(**kwargs: Any) -> FakeClient:
        seen.update(from_env=kwargs)
        return FakeClient()

    def docker_client(**kwargs: Any) -> FakeClient:
        seen.update(docker_client=kwargs)
        return FakeClient()

    monkeypatch.setitem(
        sys.modules,
        "docker",
        SimpleNamespace(from_env=from_env, DockerClient=docker_client),
    )

    ping_docker(2.5, "tcp://docker-socket-proxy:2375")
    assert seen == {
        "docker_client": {"base_url": "tcp://docker-socket-proxy:2375", "timeout": 2.5},
        "pinged": True,
        "closed": True,
    }

    seen.clear()
    await DockerProbe(call_timeout=0.5, base_url="tcp://docker-socket-proxy:2375")()
    assert seen["docker_client"] == {"base_url": "tcp://docker-socket-proxy:2375", "timeout": 0.5}
    assert seen["closed"] is True

    seen.clear()
    ping_docker(2.5)
    assert seen == {"from_env": {"timeout": 2.5}, "pinged": True, "closed": True}


async def test_the_default_client_factory_goes_through_docker_host_with_the_call_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[tuple[Any, ...]] = []
    engine = FakeEngine()

    def from_env(timeout: float) -> FakeEngine:
        opened.append(("from_env", timeout))
        return engine

    def docker_client(base_url: str, timeout: float) -> FakeEngine:
        opened.append(("DockerClient", base_url, timeout))
        return engine

    monkeypatch.setattr(
        docker_backend,
        "docker",
        SimpleNamespace(from_env=from_env, DockerClient=docker_client),
    )

    through_proxy = DockerBackend(
        Settings(
            data_dir=tmp_path,
            allow_insecure_cookies=True,
            docker_host="tcp://docker-socket-proxy:2375",
            docker_call_timeout_seconds=7,
        ),
        readiness=FakeReadiness(),
        secrets=lambda name: KEY,
        probe=_noop_ping,
    )
    assert await through_proxy.get_endpoint("alice") is None
    await through_proxy.aclose()

    direct = DockerBackend(
        Settings(data_dir=tmp_path, allow_insecure_cookies=True, docker_call_timeout_seconds=9),
        readiness=FakeReadiness(),
        secrets=lambda name: KEY,
        probe=_noop_ping,
    )
    assert await direct.get_endpoint("alice") is None
    await direct.aclose()

    assert opened == [
        ("DockerClient", "tcp://docker-socket-proxy:2375", 7),
        ("from_env", 9),
    ]
    assert engine.closed == 2
    assert connect_docker(3.0, "tcp://docker-socket-proxy:2375") is engine
    assert opened[-1] == ("DockerClient", "tcp://docker-socket-proxy:2375", 3.0)


# --- FaviconProbe (real loopback HTTP, no Docker) --------------------------------


async def _serve(status: bytes) -> tuple[asyncio.AbstractServer, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    assert server.sockets is not None
    return server, server.sockets[0].getsockname()[1]


async def _close(server: asyncio.AbstractServer) -> None:
    server.close()
    await server.wait_closed()


async def test_favicon_probe_accepts_only_a_200() -> None:
    probe = FaviconProbe(timeout=0.3)
    try:
        server, port = await _serve(b"200 OK")
        assert await probe(Endpoint("127.0.0.1", port)) is True
        await _close(server)

        server, port = await _serve(b"404 Not Found")
        assert await probe(Endpoint("127.0.0.1", port)) is False
        await _close(server)

        # Nothing is listening on that port any more.
        assert await probe(Endpoint("127.0.0.1", port)) is False
    finally:
        await probe.aclose()
    # Closed for good: a later use fails loudly instead of hanging.
    with pytest.raises(RuntimeError):
        await probe(Endpoint("127.0.0.1", port))


# --- runtime/base.py ---------------------------------------------------------------


async def test_state_store_tracks_activity_per_user() -> None:
    now = [datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)]
    store = InMemoryStateStore(clock=lambda: now[0])
    assert await store.last_active("alice") is None
    await store.touch("alice")
    assert await store.last_active("alice") == now[0]
    assert await store.last_active("bob") is None
    now[0] += timedelta(minutes=5)
    await store.touch("alice")
    assert await store.last_active("alice") == now[0]
    await store.forget("alice")
    assert await store.last_active("alice") is None


def test_in_flight_slots_are_bounded_per_user_and_safe_in_finally() -> None:
    store = InMemoryStateStore(in_flight_limit=2)
    assert store.try_acquire("alice") and store.try_acquire("alice")
    assert not store.try_acquire("alice")  # at the cap: the proxy answers 503
    assert store.try_acquire("bob")  # another user is unaffected
    store.release("alice")
    assert store.in_flight("alice") == 1
    assert store.try_acquire("alice")
    store.release("alice")
    store.release("alice")
    assert store.in_flight("alice") == 0
    store.release("alice")  # one release too many never goes negative, nor raises
    assert store.in_flight("alice") == 0
    assert store.in_flight("bob") == 1
    with pytest.raises(ValueError):
        InMemoryStateStore(in_flight_limit=0)
    assert MAX_IN_FLIGHT_PER_USER == 32


def test_stream_slots_split_from_active_requests_and_share_cap() -> None:
    store = InMemoryStateStore(in_flight_limit=2)
    assert store.try_acquire("alice")
    assert store.active_requests("alice") == 1
    assert store.open_streams("alice") == 0
    assert store.in_flight("alice") == 1

    store.convert_to_stream("alice")
    assert store.active_requests("alice") == 0
    assert store.open_streams("alice") == 1
    assert store.in_flight("alice") == 1

    assert store.try_acquire("alice")
    assert store.active_requests("alice") == 1
    assert store.open_streams("alice") == 1
    assert store.in_flight("alice") == 2
    assert not store.try_acquire("alice")  # combined active + stream hits limit=2

    store.release("alice")
    store.release_stream("alice")
    store.release_stream("alice")  # extra release_stream never goes negative
    store.convert_to_stream("alice")  # no-op when active_requests == 0
    assert store.active_requests("alice") == 0
    assert store.open_streams("alice") == 0
    assert store.in_flight("alice") == 0


def test_names_and_endpoint_encoding() -> None:
    assert container_name("alice") == "dsh-user-alice"
    assert volume_name("alice") == "dsh-home-alice"
    assert user_prefix("alice") == "/u/alice/"
    assert Endpoint("127.0.0.1", 3080).authority == "127.0.0.1:3080"
    assert Endpoint("127.0.0.1", 3080).base_url == "http://127.0.0.1:3080"
    assert Endpoint("::1", 3080).base_url == "http://[::1]:3080"  # IPv6 needs brackets
    assert Endpoint("dsh-user-alice", 3080).base_url == "http://dsh-user-alice:3080"
    assert is_user_id("alice") and is_user_id("a" * 59)
    assert not is_user_id("a" * 60)
    assert not is_user_id("Alice") and not is_user_id("")


async def test_k8s_stub_is_a_runtime_backend_that_refuses_to_run() -> None:
    backend = K8sBackend()
    assert isinstance(backend, RuntimeBackend)
    with pytest.raises(NotImplementedError):
        await backend.ping()


# --- layering and source guards ----------------------------------------------------


def test_the_runtime_abstraction_stays_free_of_docker() -> None:
    runtime_dir = GATEWAY_DIR / "app" / "runtime"
    for name in ("base.py", "token_extractor.py", "k8s_backend.py"):
        source = (runtime_dir / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:import docker\b|from docker\b)", source, re.MULTILINE), name


def test_the_backend_has_no_code_path_that_execs_or_deletes_volumes() -> None:
    source = (GATEWAY_DIR / "app" / "runtime" / "docker_backend.py").read_text(encoding="utf-8")
    for forbidden in (
        "exec_run",
        ".prune(",
        "volumes.remove",
        "force=True",
        "v=True",
        "containers.run(",
        "auto_remove",
        "privileged",
    ):
        assert forbidden not in source, forbidden


# --- config.py (layer 4) -------------------------------------------------------------

LAYER4_ENV = tuple(field.upper() for field in Settings.model_fields)


def _clear_setting_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in LAYER4_ENV:
        monkeypatch.delenv(name, raising=False)


def test_settings_dial_containers_by_name_on_the_shared_network(tmp_path: Path) -> None:
    # The defaults are those of deploy/docker-compose.dev.yml, so a stock stack sets neither.
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    assert (settings.docker_network, settings.internal_gateway_url) == (
        "openharness",
        "http://gateway:8080",
    )
    assert settings.llm_internal_base_url == "http://gateway:8080/internal/llm/v1"
    # Nothing can put a container on a host port any more: no mode, no bind address.
    assert not {"runtime_network_mode", "container_host_bind"} & set(Settings.model_fields)

    for network in ("bad name", "/no", "-no", "a b"):
        with pytest.raises(ValidationError, match="network name"):
            Settings(data_dir=tmp_path, allow_insecure_cookies=True, docker_network=network)
    for url in ("gateway:8080", "http://gateway:8080/x", "ftp://gateway:8080"):
        with pytest.raises(ValidationError, match="INTERNAL_GATEWAY_URL"):
            Settings(data_dir=tmp_path, allow_insecure_cookies=True, internal_gateway_url=url)


def test_blank_network_and_internal_url_mean_the_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``VAR=`` in an env file means "not set"; it must not fail validation."""
    _clear_setting_env(monkeypatch)
    monkeypatch.setenv("DOCKER_NETWORK", "")
    monkeypatch.setenv("INTERNAL_GATEWAY_URL", "   ")
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True)
    assert settings.docker_network == "openharness"
    assert settings.internal_gateway_url == "http://gateway:8080"


@pytest.mark.parametrize(
    "origin, normalised, host",
    [
        ("https://portal.local", "https://portal.local", "portal.local"),
        ("https://portal.local:8443/", "https://portal.local:8443", "portal.local:8443"),
        ("http://10.0.0.5:8080", "http://10.0.0.5:8080", "10.0.0.5:8080"),
    ],
)
def test_public_origin_is_normalised(
    tmp_path: Path, origin: str, normalised: str, host: str
) -> None:
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True, public_origin=origin)
    assert settings.public_origin == normalised
    assert settings.public_host == host


@pytest.mark.parametrize(
    "origin", ["portal.local", "https://portal.local/u", "https://portal.local?x=1", "ftp://portal.local"]
)
def test_public_origin_must_be_an_origin(tmp_path: Path, origin: str) -> None:
    with pytest.raises(ValidationError, match="PUBLIC_ORIGIN"):
        Settings(data_dir=tmp_path, allow_insecure_cookies=True, public_origin=origin)


def test_container_memory_must_be_a_size(tmp_path: Path) -> None:
    for memory in ("2 G", "-1", "2gib", "two"):
        with pytest.raises(ValidationError, match="CONTAINER_MEMORY"):
            Settings(data_dir=tmp_path, allow_insecure_cookies=True, container_memory=memory)
    settings = Settings(data_dir=tmp_path, allow_insecure_cookies=True, container_memory="2GB")
    assert settings.container_memory == "2gb"


def test_env_example_layer4_defaults_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switched on, the runtime lines of deploy/.env.dev.example load as written."""
    _clear_setting_env(monkeypatch)
    from_example = Settings(
        data_dir=tmp_path, allow_insecure_cookies=True, _env_file=activated(tmp_path)
    )
    assert from_example.docker_network == "openharness"
    assert from_example.internal_gateway_url == "http://gateway:8080"
    assert from_example.llm_metering_enabled is True
    assert from_example.container_memory == "2g"
    assert from_example.container_cpus == 2
    assert from_example.container_pids_limit == 256
    assert from_example.container_log_max_size == "10m"
    assert from_example.container_log_max_file == 3
    assert from_example.container_start_timeout_seconds == 120
    assert from_example.docker_call_timeout_seconds == 15
    assert from_example.public_origin == "https://localhost:8443"
    assert from_example.container_telemetry_mode == "DISABLED"


async def test_ready_cache_hits_expires_and_invalidates(tmp_path: Path) -> None:
    now = [100.0]
    engine = FakeEngine()
    readiness = FakeReadiness()
    backend = DockerBackend(
        Settings(data_dir=tmp_path, allow_insecure_cookies=True),
        client_factory=lambda _timeout: engine,
        readiness=readiness,
        secrets=lambda name: KEY if name == KEY_ENV else None,
        probe=_noop_ping,
        poll_interval=0.01,
        gateway_secret=GATEWAY_SECRET,
        ready_cache_ttl=5.0,
        clock=lambda: now[0],
    )
    endpoint = await backend.ensure_running("alice", role="default", spec=make_spec())
    calls_after_launch = readiness.calls
    inspects_after_launch = engine.count("containers.get")

    # Cache hit: repeated get_ready_endpoint does zero inspect and zero readiness probes.
    for _ in range(5):
        assert await backend.get_ready_endpoint("alice") == endpoint
    assert readiness.calls == calls_after_launch
    assert engine.count("containers.get") == inspects_after_launch

    # Cache expiry re-probes and re-populates.
    now[0] += 5.0
    assert await backend.get_ready_endpoint("alice") == endpoint
    assert readiness.calls == calls_after_launch + 1
    assert engine.count("containers.get") == inspects_after_launch + 1

    # Explicit invalidation forces a fresh probe on the next check.
    backend.invalidate_ready("alice")
    assert await backend.get_ready_endpoint("alice") == endpoint
    assert readiness.calls == calls_after_launch + 2

    # stop() clears the readiness cache even before TTL expires.
    await backend.stop("alice")
    assert await backend.get_ready_endpoint("alice") is None


def test_host_data_dir_translates_only_mounts_under_data_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    inside = data_dir / "rendered" / "default" / "cordis.patch.yml"
    outside = tmp_path / "external" / "skills"
    settings = Settings(
        data_dir=data_dir,
        host_data_dir="/opt/openharness/data",
        allow_insecure_cookies=True,
    )
    backend = DockerBackend(
        settings,
        client_factory=lambda _timeout: FakeEngine(),
        readiness=FakeReadiness(),
        secrets=lambda _name: KEY,
        probe=_noop_ping,
        gateway_secret=GATEWAY_SECRET,
    )
    spec = ContainerLaunchSpec(
        image=IMAGE,
        env={"DSH_BUNDLED_SKILL_DIR": SKILLS_MOUNT},
        mounts=[
            MountSpec(source=str(outside), target=SKILLS_MOUNT, read_only=True),
            MountSpec(source=str(inside), target=PATCH_MOUNT, read_only=True),
        ],
        patch_yaml="[]\n",
        patch_path=str(inside),
        llm_api_key_env=KEY_ENV,
        llm_proxy_token_env=LLM_TOKEN_ENV,
    )
    engine = FakeEngine()
    env = backend._container_env("alice", spec, role="default", shell_id="a" * 32)
    job = backend._create_job("alice", "default", spec, env)
    job(engine)
    create_volumes = engine.store["dsh-user-alice"].kwargs["volumes"]
    assert "/opt/openharness/data/rendered/default/cordis.patch.yml" in create_volumes
    assert str(outside) in create_volumes
