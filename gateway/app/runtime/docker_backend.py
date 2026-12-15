"""``DockerBackend`` — the phase-1 ``RuntimeBackend`` on docker-py.

Red line 3: every docker-py call runs in ``asyncio.to_thread`` behind a
semaphore, and each call opens a client with its own timeout. asyncio can stop
waiting for a thread but cannot stop the thread, so the client-side timeout is
what bounds it. The semaphore slot is held until the call really ends, even
when the awaiting request was cancelled meanwhile.

Lifecycle of one user's container, all under that user's lock:
- absent -> ensure the personal volume -> create -> start
- ``created`` / ``exited`` -> start (recreated first if the image or role
  moved on, the shell is ``dead``, or its network was replaced)
- ``running`` -> reuse
then poll ``GET /favicon.svg`` until DSH answers. No code path deletes a
volume, and nothing is touched unless it is named ``dsh-user-<user_id>`` and
carries this backend's labels.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, TypeVar

import docker
import httpx
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.types import LogConfig

from app.audit import AuditStore, record_audit
from app.auth.llm_tokens import derive_llm_token
from app.auth.tokens import derive_container_token
from app.config import Settings
from app.presets.schemas import PERSONAL_VOLUME, SKILLS_MOUNT, ContainerLaunchSpec
from app.runtime.activity import ActivityTracker
from app.runtime.safe_sleep import SafeSleepOutcome, check_safe_to_sleep
from app.runtime.base import (
    CONTAINER_PORT,
    CREATED_AT_LABEL,
    LOG_TAIL_LINES,
    MANAGED_BY,
    MANAGED_BY_LABEL,
    PRESET_HASH_LABEL,
    ROLE_LABEL,
    SHELL_ID_LABEL,
    USER_LABEL,
    VOLUME_HELPER_LABEL,
    VOLUME_HELPER_VALUE,
    BackendError,
    CapacityError,
    ContainerExitedError,
    ContainerNetworkIdentity,
    ContainerShellExistsError,
    ContainerStillRunningError,
    DockerUnavailableError,
    Endpoint,
    ImageMissingError,
    LaunchTimeoutError,
    ManagedContainer,
    ManagedVolume,
    MissingSecretError,
    NotFoundError,
    RuntimeBackend,
    UnmanagedContainerError,
    UnmanagedVolumeError,
    VolumeMeasurement,
    container_name,
    is_user_id,
    user_prefix,
    volume_name,
)
from app.runtime.docker_probe import DockerProbe, retrieve_exception
from app.runtime.duration import RunDurationStore, safe_record_stop

logger = logging.getLogger(__name__)

T = TypeVar("T")

Readiness = Callable[[Endpoint], Awaitable[bool]]
Secrets = Callable[[str], str | None]

# Cold start measured at 2.8~3.6 s [实测值]; 0.2 s keeps the wait short without
# hammering the engine.
_POLL_INTERVAL_SECONDS = 0.2
_PROBE_TIMEOUT_SECONDS = 2.0
_DEFAULT_READY_CACHE_TTL_SECONDS = 5.0
# ADR-003: container is the boundary — non-root image plus no capabilities.
_CAP_DROP = ["ALL"]
_SECURITY_OPT = ["no-new-privileges:true"]
# A shell in one of these states only needs ``start``.
_STARTABLE = frozenset({"created", "exited"})
# Read-only directory walk + filesystem capacity probe executed inside a throwaway
# container without EXEC=1 (P2-3 verified).
_VOLUME_PROBE_JS = (
    "const fs=require('fs'),path=require('path');"
    "const root='/home/node/.dsh';const t0=Date.now();"
    "let bytes=0,files=0;const stack=[root];"
    "while(stack.length){const dir=stack.pop();"
    "let entries;try{entries=fs.readdirSync(dir,{withFileTypes:true});}catch{continue;}"
    "for(const e of entries){const p=path.join(dir,e.name);"
    "if(e.isDirectory())stack.push(p);"
    "else if(e.isFile()){try{bytes+=fs.statSync(p).size;files++;}catch{}}}}"
    "let total_bytes=null,free_bytes=null;"
    "try{const s=fs.statfsSync(root);total_bytes=s.blocks*s.bsize;free_bytes=s.bavail*s.bsize;}catch{}"
    "console.log(JSON.stringify({bytes,files,walk_ms:Date.now()-t0,total_bytes,free_bytes}));"
)


def _volume_labels(vol: Any) -> dict[str, str]:
    attrs = getattr(vol, "attrs", None) or {}
    labels = attrs.get("Labels")
    if isinstance(labels, dict):
        return labels
    fallback = getattr(vol, "labels", None)
    return fallback if isinstance(fallback, dict) else {}


def connect_docker(timeout: float, base_url: str | None) -> docker.DockerClient:
    """Open a client for exactly one call, carrying that call's timeout."""
    if base_url is None:
        return docker.from_env(timeout=timeout)
    return docker.DockerClient(base_url=base_url, timeout=timeout)


class FaviconProbe:
    """Default readiness check: ``GET /favicon.svg`` answers 200.

    Bare ``/`` is 401 until the launch handshake, so it cannot tell ready from
    not. ``trust_env=False`` keeps a developer machine's HTTP proxy out of the
    path to the container.
    """

    def __init__(self, timeout: float = _PROBE_TIMEOUT_SECONDS) -> None:
        self._client = httpx.AsyncClient(trust_env=False, timeout=timeout)

    async def __call__(self, endpoint: Endpoint) -> bool:
        try:
            response = await self._client.get(f"{endpoint.base_url}/favicon.svg")
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    async def aclose(self) -> None:
        await self._client.aclose()


def _labels_of(attrs: dict[str, Any]) -> dict[str, str]:
    return (attrs.get("Config") or {}).get("Labels") or {}


def _state_of(attrs: dict[str, Any] | None) -> str:
    return ((attrs or {}).get("State") or {}).get("Status") or "unknown"


def _networks_of(attrs: dict[str, Any]) -> dict[str, Any]:
    return (attrs.get("NetworkSettings") or {}).get("Networks") or {}


def _is_managed(attrs: dict[str, Any], user_id: str, network: str) -> bool:
    labels = _labels_of(attrs)
    network_mode = (attrs.get("HostConfig") or {}).get("NetworkMode")
    return (
        labels.get(MANAGED_BY_LABEL) == MANAGED_BY
        and labels.get(USER_LABEL) == user_id
        and (network_mode == network or network in _networks_of(attrs))
    )


def _require_managed(attrs: dict[str, Any], user_id: str, network: str) -> None:
    """Refuse to touch anything that is not this backend's container for ``user_id``."""
    if not _is_managed(attrs, user_id, network):
        raise UnmanagedContainerError(
            f"container {attrs.get('Name', '').lstrip('/')} exists but is not an "
            f"OpenWebHarness container for {user_id} on network {network}"
        )


def _to_managed(attrs: dict[str, Any], network: str) -> ManagedContainer | None:
    """Snapshot one container, or ``None`` when it is not a user sandbox.

    ``managed-by=openharness`` is also a convenient label for the gateway's
    own compose services. A workspace must have the canonical name, the user
    label and the configured runtime network.
    """
    labels = _labels_of(attrs)
    user_id = labels.get(USER_LABEL)
    name = (attrs.get("Name") or "").lstrip("/")
    if (
        user_id is None
        or not is_user_id(user_id)
        or name != container_name(user_id)
        or not _is_managed(attrs, user_id, network)
    ):
        return None
    state = attrs.get("State") or {}
    # Keep only the release ID, never expose the host mount path.
    skills_release = None
    for mount in attrs.get("Mounts") or ():
        if mount.get("Destination") == SKILLS_MOUNT:
            source = PurePosixPath((mount.get("Source") or "").replace("\\", "/"))
            if source.parent.parent.name == "releases":
                skills_release = source.parent.name
            break
    return ManagedContainer(
        user_id=user_id,
        name=name,
        container_id=attrs.get("Id", ""),
        state=_state_of(attrs),
        image=(attrs.get("Config") or {}).get("Image", ""),
        role=labels.get(ROLE_LABEL),
        created_at=_docker_time(attrs.get("Created")),
        finished_at=_docker_time(state.get("FinishedAt")),
        exit_code=int(state.get("ExitCode") or 0),
        preset_hash=labels.get(PRESET_HASH_LABEL),
        started_at=_docker_time(state.get("StartedAt")),
        skills_release=skills_release,
    )


def _docker_time(value: Any) -> datetime | None:
    """Docker reports ``Created`` as epoch seconds and ``FinishedAt`` as RFC 3339."""
    try:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            parsed = datetime.fromtimestamp(value, timezone.utc)
        else:
            parsed = datetime.fromisoformat(str(value))
    except (ValueError, OverflowError, OSError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    # 0001-01-01T00:00:00Z is Docker's "never started / never finished".
    return None if parsed.year <= 1 else parsed


def _brief(exc: BaseException) -> str:
    return " ".join(str(exc).split())[:300] or type(exc).__name__


def _exited(user_id: str, attrs: dict[str, Any]) -> ContainerExitedError:
    return ContainerExitedError(user_id, int((attrs.get("State") or {}).get("ExitCode") or 0))


class DockerBackend(RuntimeBackend):
    """One hardened DSH container per user on a Docker engine or socket-proxy.

    At most one launch, stop or remove is in progress per user. Launches are
    additionally single-flight: concurrent ``ensure_running`` calls for the
    same user join one task, and that task outlives a cancelled caller so a
    half-started container is never left behind.

    While a user's container is stopping, ``get_ready_endpoint`` reports it
    not ready. A request arriving mid-stop (the reaper may be the one
    stopping) then queues a launch behind the stop instead of being proxied
    into a container that is about to exit.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[[float], Any] | None = None,
        readiness: Readiness | None = None,
        secrets: Secrets | None = None,
        probe: Callable[[], Awaitable[None]] | None = None,
        poll_interval: float = _POLL_INTERVAL_SECONDS,
        ready_cache_ttl: float = _DEFAULT_READY_CACHE_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
        activity: ActivityTracker | None = None,
        audit: AuditStore | None = None,
        duration: RunDurationStore | None = None,
        gateway_secret: bytes | None = None,
    ) -> None:
        if ready_cache_ttl < 0:
            raise ValueError("ready_cache_ttl must be >= 0")
        self._settings = settings
        base_url = settings.docker_host
        # Tests inject a factory; it is the only place a docker client is opened.
        self._connect = client_factory or (lambda timeout: connect_docker(timeout, base_url))
        self._favicon: FaviconProbe | None = None
        if readiness is None:
            self._favicon = FaviconProbe()
            readiness = self._favicon
        self._readiness = readiness
        self._secrets = secrets if secrets is not None else os.environ.get
        self._poll_interval = poll_interval
        self._ready_cache_ttl = ready_cache_ttl
        self._clock = clock or time.monotonic
        self._activity = activity
        self._audit = audit
        self._duration = duration
        self._gateway_secret = gateway_secret
        self._lru_evictions_total = 0
        # One bounded, shared in-flight ping for concurrent /readyz callers.
        self._ping: Callable[[], Awaitable[None]] = probe or DockerProbe(
            call_timeout=settings.readyz_timeout_seconds, base_url=base_url
        )
        # Created on first use so each primitive binds to the running loop.
        self._slots: asyncio.Semaphore | None = None
        self._gate: asyncio.Lock | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._launches: dict[str, asyncio.Task[Endpoint]] = {}
        self._ready_cache: dict[str, tuple[Endpoint, float]] = {}
        self._identity_cache: dict[str, tuple[ContainerNetworkIdentity, float]] = {}
        self._ready_epoch: dict[str, int] = {}
        # Users whose stop has begun and not ended; reference-counted so
        # overlapping stops never drop the gate early.
        self._stopping: dict[str, int] = {}

    @property
    def lru_evictions_total(self) -> int:
        return self._lru_evictions_total

    def attach_evictor(
        self,
        activity: ActivityTracker,
        *,
        audit: AuditStore | None = None,
        duration: RunDurationStore | None = None,
    ) -> None:
        """Wire the Fail-Closed LRU dependencies when assembled in ``create_app``."""
        self._activity = activity
        if audit is not None:
            self._audit = audit
        if duration is not None:
            self._duration = duration

    def attach_audit(self, audit: AuditStore) -> None:
        self._audit = audit

    def attach_duration(self, duration: RunDurationStore) -> None:
        self._duration = duration

    # --- RuntimeBackend ----------------------------------------------------

    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        self._check_user_id(user_id)
        pending = self._launches.get(user_id)
        if pending is None or pending.done():
            pending = asyncio.create_task(self._launch(user_id, role, spec))
            self._launches[user_id] = pending
            # The launch outlives callers that are cancelled while waiting.
            pending.add_done_callback(retrieve_exception)
        return await asyncio.shield(pending)

    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        self._check_user_id(user_id)
        attrs = await self._inspect(container_name(user_id))
        if attrs is None or not _is_managed(attrs, user_id, self._settings.docker_network):
            return None
        if _state_of(attrs) != "running":
            return None
        return self._endpoint_of(attrs)

    def invalidate_ready(self, user_id: str) -> None:
        self._ready_cache.pop(user_id, None)
        self._identity_cache.pop(user_id, None)
        self._ready_epoch[user_id] = self._ready_epoch.get(user_id, 0) + 1

    async def get_container_identity(self, user_id: str) -> ContainerNetworkIdentity | None:
        """Resolve the running container's IP on ``DOCKER_NETWORK`` plus role & shell_id labels."""
        self._check_user_id(user_id)
        if user_id in self._stopping:
            return None
        if self._ready_cache_ttl > 0:
            cached = self._identity_cache.get(user_id)
            if cached is not None:
                identity, expires_at = cached
                if self._clock() < expires_at:
                    return identity
                self._identity_cache.pop(user_id, None)
        attrs = await self._inspect(container_name(user_id))
        if attrs is None or not _is_managed(attrs, user_id, self._settings.docker_network):
            return None
        if _state_of(attrs) != "running":
            return None
        net_entry = _networks_of(attrs).get(self._settings.docker_network)
        ip_address = (net_entry or {}).get("IPAddress") if isinstance(net_entry, dict) else None
        if not isinstance(ip_address, str) or not ip_address.strip():
            return None
        labels = _labels_of(attrs)
        identity = ContainerNetworkIdentity(
            user_id=user_id,
            ip_address=ip_address.strip(),
            role=labels.get(ROLE_LABEL),
            shell_id=labels.get(SHELL_ID_LABEL),
            source_type="user",
        )
        if self._ready_cache_ttl > 0 and user_id not in self._stopping:
            self._identity_cache[user_id] = (identity, self._clock() + self._ready_cache_ttl)
        return identity

    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        self._check_user_id(user_id)
        if user_id in self._stopping:
            return None
        if user_id in self._launches:
            self.invalidate_ready(user_id)
            return None
        if self._ready_cache_ttl > 0:
            cached = self._ready_cache.get(user_id)
            if cached is not None:
                endpoint, expires_at = cached
                if self._clock() < expires_at:
                    return endpoint
                self._ready_cache.pop(user_id, None)
        epoch = self._ready_epoch.get(user_id, 0)
        endpoint = await self.get_endpoint(user_id)
        if (
            endpoint is not None
            and self._ready_epoch.get(user_id, 0) == epoch
            and user_id not in self._launches
            and user_id not in self._stopping
        ):
            if (
                await self._readiness(endpoint)
                and self._ready_epoch.get(user_id, 0) == epoch
                and user_id not in self._launches
                and user_id not in self._stopping
            ):
                if self._ready_cache_ttl > 0:
                    self._ready_cache[user_id] = (endpoint, self._clock() + self._ready_cache_ttl)
                return endpoint
        return None

    async def read_tail_logs(self, user_id: str, lines: int = LOG_TAIL_LINES) -> str:
        self._check_user_id(user_id)
        name = container_name(user_id)
        lines = max(1, min(lines, LOG_TAIL_LINES))

        def job(client: Any) -> str:
            container = client.containers.get(name)
            _require_managed(container.attrs, user_id, self._settings.docker_network)
            raw = container.logs(tail=lines, stdout=True, stderr=True)
            return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)

        return await self._docker(job)

    async def stop(self, user_id: str) -> None:
        self._check_user_id(user_id)
        # From here until the stop ends, readiness answers "no" without an
        # engine round trip; the launch that follows waits on the user lock.
        self._stopping[user_id] = self._stopping.get(user_id, 0) + 1
        try:
            self.invalidate_ready(user_id)
            name = container_name(user_id)
            grace = self._settings.container_stop_timeout_seconds
            await self._settle(user_id)
            self.invalidate_ready(user_id)
            async with self._lock(user_id):
                self.invalidate_ready(user_id)
                attrs = await self._inspect(name)
                if attrs is None:
                    return
                _require_managed(attrs, user_id, self._settings.docker_network)
                if _state_of(attrs) != "running":
                    return
                try:
                    # The daemon gets ``grace`` seconds for SIGTERM before SIGKILL;
                    # the client waits a little longer than that.
                    await self._docker(
                        lambda client: client.containers.get(name).stop(timeout=grace),
                        timeout=grace + self._settings.docker_call_timeout_seconds,
                    )
                except NotFoundError:
                    return
                finally:
                    self.invalidate_ready(user_id)
                logger.info("container stopped user=%s", user_id)
        finally:
            remaining = self._stopping.get(user_id, 0) - 1
            if remaining <= 0:
                self._stopping.pop(user_id, None)
            else:
                self._stopping[user_id] = remaining

    async def remove(self, user_id: str) -> None:
        self._check_user_id(user_id)
        self.invalidate_ready(user_id)
        name = container_name(user_id)
        await self._settle(user_id)
        self.invalidate_ready(user_id)
        async with self._lock(user_id):
            self.invalidate_ready(user_id)
            attrs = await self._inspect(name)
            if attrs is None:
                return
            _require_managed(attrs, user_id, self._settings.docker_network)
            if _state_of(attrs) == "running":
                raise ContainerStillRunningError(f"container for {user_id} is running; stop it first")
            await self._remove_shell(name)
            self.invalidate_ready(user_id)

    async def list_managed(self) -> list[ManagedContainer]:
        def job(client: Any) -> list[ManagedContainer]:
            containers = client.containers.list(
                all=True,
                filters={"label": f"{MANAGED_BY_LABEL}={MANAGED_BY}"},
                ignore_removed=True,
            )
            network = self._settings.docker_network
            return [
                item for container in containers
                if (item := _to_managed(container.attrs, network)) is not None
            ]

        return await self._docker(job)

    async def list_managed_volumes(self) -> list[ManagedVolume]:
        max_len = self._settings.max_user_len

        def job(client: Any) -> list[ManagedVolume]:
            volumes = client.volumes.list(
                filters={"label": f"{MANAGED_BY_LABEL}={MANAGED_BY}"}
            )
            found: list[ManagedVolume] = []
            for vol in volumes:
                labels = _volume_labels(vol)
                if labels.get(MANAGED_BY_LABEL) != MANAGED_BY:
                    continue
                uid = labels.get(USER_LABEL)
                if not uid or not is_user_id(uid, max_len=max_len):
                    continue
                if vol.name != volume_name(uid):
                    continue
                attrs = getattr(vol, "attrs", None) or {}
                found.append(
                    ManagedVolume(
                        user_id=uid,
                        name=vol.name,
                        created_at=_docker_time(attrs.get("CreatedAt")),
                    )
                )
            return found

        return await self._docker(job)

    async def measure_volume(
        self, user_id: str, *, image: str, timeout: float = 30.0
    ) -> VolumeMeasurement:
        self._check_user_id(user_id)
        vol_name = volume_name(user_id)
        probe_name = f"owh-volprobe-{user_id}-{secrets.token_hex(4)}"
        client_timeout = max(
            timeout + self._settings.docker_call_timeout_seconds,
            self._settings.docker_call_timeout_seconds,
        )

        def job(client: Any) -> VolumeMeasurement:
            try:
                vol = client.volumes.get(vol_name)
            except NotFound as exc:
                raise NotFoundError(f"volume for {user_id} not found") from exc
            labels = _volume_labels(vol)
            if labels.get(MANAGED_BY_LABEL) != MANAGED_BY or labels.get(USER_LABEL) != user_id:
                raise UnmanagedVolumeError(
                    f"volume {vol_name} is not managed by {MANAGED_BY} for {user_id}"
                )
            try:
                client.images.get(image)
            except ImageNotFound as exc:
                raise ImageMissingError(f"image not present locally: {image}") from exc

            container = None
            finished = False
            started = time.monotonic()
            try:
                container = client.containers.create(
                    image=image,
                    name=probe_name,
                    entrypoint=["node", "-e", _VOLUME_PROBE_JS],
                    # NEVER label helper containers with managed-by=openharness.
                    labels={VOLUME_HELPER_LABEL: VOLUME_HELPER_VALUE},
                    volumes={vol_name: {"bind": PERSONAL_VOLUME, "mode": "ro"}},
                    network_mode="none",
                    read_only=True,
                    cap_drop=list(_CAP_DROP),
                    security_opt=list(_SECURITY_OPT),
                    mem_limit="256m",
                    pids_limit=64,
                )
                container.start()
                waited = container.wait(timeout=timeout)
                finished = True
                status_code = waited.get("StatusCode") if isinstance(waited, dict) else None
                raw_logs = container.logs(stdout=True, stderr=True)
                text = (
                    raw_logs.decode("utf-8", errors="replace")
                    if isinstance(raw_logs, bytes)
                    else str(raw_logs)
                )
            finally:
                if container is not None:
                    if not finished:
                        try:
                            container.stop(timeout=1)
                        except (NotFound, DockerException):
                            pass
                    try:
                        container.remove(v=False, force=False)
                    except NotFound:
                        pass
                    except DockerException as exc:
                        logger.warning(
                            "volume probe cleanup failed name=%s: %s",
                            probe_name,
                            type(exc).__name__,
                        )

            if status_code != 0:
                raise BackendError(f"volume probe exited with code {status_code} for {user_id}")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if not lines:
                raise BackendError(f"volume probe produced no output for {user_id}")
            try:
                payload = json.loads(lines[-1])
            except ValueError as exc:
                raise BackendError(f"volume probe output invalid for {user_id}") from exc
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            return VolumeMeasurement(
                user_id=user_id,
                volume_name=vol_name,
                bytes_used=max(0, int(payload.get("bytes", 0))),
                file_count=max(0, int(payload.get("files", 0))),
                fs_total_bytes=(
                    int(payload["total_bytes"]) if payload.get("total_bytes") is not None else None
                ),
                fs_free_bytes=(
                    int(payload["free_bytes"]) if payload.get("free_bytes") is not None else None
                ),
                scan_ms=max(0, int(payload.get("walk_ms", elapsed_ms))),
            )

        return await self._docker(job, timeout=client_timeout)

    async def delete_volume(self, user_id: str) -> None:
        """The ONLY controlled method allowed to delete ``dsh-home-<uid>``."""
        self._check_user_id(user_id)
        if user_id in self._launches:
            raise ContainerShellExistsError(f"container launch in flight for {user_id}")
        async with self._lock(user_id):
            if user_id in self._launches:
                raise ContainerShellExistsError(f"container launch in flight for {user_id}")
            name = container_name(user_id)
            attrs = await self._inspect(name)
            if attrs is not None:
                raise ContainerShellExistsError(f"container shell still exists for {user_id}")
            vol_name = volume_name(user_id)

            def job(client: Any) -> None:
                try:
                    vol = client.volumes.get(vol_name)
                except NotFound as exc:
                    raise NotFoundError(f"volume for {user_id} not found") from exc
                labels = _volume_labels(vol)
                if labels.get(MANAGED_BY_LABEL) != MANAGED_BY or labels.get(USER_LABEL) != user_id:
                    raise UnmanagedVolumeError(
                        f"volume {vol_name} is not managed by {MANAGED_BY} for {user_id}"
                    )
                vol.remove(force=False)

            await self._docker(job)
            logger.info("personal volume deleted user=%s volume=%s", user_id, vol_name)

    async def ping(self) -> None:
        await self._ping()

    async def aclose(self) -> None:
        for task in list(self._launches.values()):
            task.cancel()
        if self._launches:
            await asyncio.gather(*self._launches.values(), return_exceptions=True)
        if self._favicon is not None:
            await self._favicon.aclose()

    # --- launching -----------------------------------------------------------

    async def _launch(self, user_id: str, role: str, spec: ContainerLaunchSpec) -> Endpoint:
        self.invalidate_ready(user_id)
        try:
            async with self._lock(user_id):
                return await self._bring_up(user_id, role, spec)
        except BackendError as exc:
            logger.warning("launch failed user=%s: %s", user_id, exc)
            raise
        finally:
            if self._launches.get(user_id) is asyncio.current_task():
                del self._launches[user_id]

    async def _bring_up(self, user_id: str, role: str, spec: ContainerLaunchSpec) -> Endpoint:
        shell_id = secrets.token_hex(16)
        env = self._container_env(user_id, spec, role=role, shell_id=shell_id)  # a missing key fails before any Docker call
        name = container_name(user_id)
        # The gate makes the capacity check exact: the container this launch
        # starts is counted by the next launcher. The readiness wait runs
        # outside it, so one slow boot never holds up other users.
        async with self._creation_gate():
            attrs = await self._inspect(name)
            if attrs is not None:
                _require_managed(attrs, user_id, self._settings.docker_network)
            if attrs is None or _state_of(attrs) != "running":
                replace = attrs is None
                if attrs is not None:
                    state = _state_of(attrs)
                    if state not in _STARTABLE and state != "dead":
                        raise BackendError(
                            f"container {name} is in state {state!r}; leaving it alone"
                        )
                    # A dead shell, or one pinning an old image, role, or preset
                    # hash, or still on a network that was replaced, is rebuilt;
                    # the volume stays.
                    replace = state == "dead" or await self._is_stale(attrs, role, spec)
                await self._reserve_capacity(exclude_user_id=user_id)
                if replace:
                    if attrs is not None:
                        await self._remove_shell(name)
                    await self._ensure_volume(user_id)
                    attrs = await self._docker(
                        self._create_job(user_id, role, spec, env, shell_id=shell_id)
                    )
                await self._start(name)
                attrs = await self._inspect(name)
                if attrs is None:
                    raise BackendError(f"container {name} disappeared while starting")
                # A DSH that dies at once (bad patch, bad env) never gets a port:
                # report the exit, not a missing-port puzzle.
                if _state_of(attrs) != "running":
                    raise _exited(user_id, attrs)
        # Every path confirms readiness, so a container that is merely "running"
        # (still booting after a gateway restart) is never handed out early.
        return await self._wait_ready(user_id, self._endpoint_of(attrs))

    def _container_env(
        self,
        user_id: str,
        spec: ContainerLaunchSpec,
        *,
        role: str = "",
        shell_id: str = "",
    ) -> dict[str, str]:
        env = dict(spec.env)
        # The real upstream key stays in the gateway, which forwards with it; a
        # container only ever holds the virtual token it presents back (ADR-004).
        if not self._secrets(spec.llm_api_key_env):
            raise MissingSecretError(
                f"environment variable {spec.llm_api_key_env} is not set in the gateway"
            )
        if self._gateway_secret is None:
            raise MissingSecretError("gateway secret is not configured for LLM proxy tokens")
        env[spec.llm_proxy_token_env] = derive_llm_token(
            self._gateway_secret,
            user_id=user_id,
            role=role,
            source_type="user",
            shell_id=shell_id,
        )
        if spec.companion_token_envs:
            if self._gateway_secret is None:
                raise MissingSecretError("gateway secret is not configured for companion tokens")
            derived = derive_container_token(
                self._gateway_secret,
                purpose="companion",
                user_id=user_id,
                role=role,
                source_type="user",
                shell_id=shell_id,
            )
            for env_name in spec.companion_token_envs:
                env[env_name] = derived
        env["DSH_TELEMETRY_MODE"] = self._settings.container_telemetry_mode
        settings = self._settings
        if settings.public_origin is not None:
            env["DSH_PUBLIC_URL"] = f"{settings.public_origin}{user_prefix(user_id)}"
        trusted: list[str] = []
        if settings.public_host:
            trusted.append(settings.public_host)
        # DSH trusts its own IP but not its own name, and the gateway dials
        # by name because the IP changes on every restart.
        trusted.append(container_name(user_id))
        if trusted:
            env["DSH_TRUSTED_HOSTS"] = ",".join(dict.fromkeys(trusted))
        return env

    def _translate_host_mount(self, source: str) -> str:
        host_data_dir = self._settings.host_data_dir
        if not host_data_dir:
            return source
        try:
            rel = Path(source).resolve().relative_to(self._settings.data_dir)
        except ValueError:
            return source
        base = host_data_dir.rstrip("/\\")
        rel_posix = PurePosixPath(*rel.parts).as_posix()
        if not rel_posix or rel_posix == ".":
            return host_data_dir
        sep = "\\" if ("\\" in base and "/" not in base) else "/"
        if sep == "\\":
            return f"{base}\\{'\\'.join(rel.parts)}"
        return f"{base}/{rel_posix}"

    def _create_job(
        self,
        user_id: str,
        role: str,
        spec: ContainerLaunchSpec,
        env: dict[str, str],
        *,
        shell_id: str = "",
    ) -> Callable[[Any], dict[str, Any]]:
        settings = self._settings
        # docker-py keys this dict by the host side: {source: {bind: target}}.
        volumes = {
            self._translate_host_mount(mount.source): {
                "bind": mount.target,
                "mode": "ro" if mount.read_only else "rw",
            }
            for mount in spec.mounts
        }
        volumes[volume_name(user_id)] = {"bind": PERSONAL_VOLUME, "mode": "rw"}
        labels = {
            MANAGED_BY_LABEL: MANAGED_BY,
            USER_LABEL: user_id,
            ROLE_LABEL: role,
            PRESET_HASH_LABEL: spec.preset_hash,
            SHELL_ID_LABEL: shell_id or secrets.token_hex(16),
            CREATED_AT_LABEL: datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        kwargs: dict[str, Any] = {
            "name": container_name(user_id),
            "environment": env,
            "labels": labels,
            "volumes": volumes,
            "mem_limit": settings.container_memory,
            "nano_cpus": int(settings.container_cpus * 1_000_000_000),
            "pids_limit": settings.container_pids_limit,
            "cap_drop": list(_CAP_DROP),
            "security_opt": list(_SECURITY_OPT),
            "log_config": LogConfig(
                type=LogConfig.types.JSON,
                config={
                    "max-size": settings.container_log_max_size,
                    "max-file": str(settings.container_log_max_file),
                },
            ),
            # Reached by name on the shared network; no port is published.
            "network": settings.docker_network,
        }

        def job(client: Any) -> dict[str, Any]:
            return client.containers.create(spec.image, **kwargs).attrs

        return job

    async def _wait_ready(self, user_id: str, endpoint: Endpoint) -> Endpoint:
        name = container_name(user_id)
        budget = self._settings.container_start_timeout_seconds
        started = time.monotonic()
        try:
            async with asyncio.timeout(budget):
                while True:
                    if await self._readiness(endpoint):
                        logger.info(
                            "container ready user=%s endpoint=%s after %.2fs",
                            user_id,
                            endpoint.authority,
                            time.monotonic() - started,
                        )
                        if self._ready_cache_ttl > 0:
                            self._ready_cache[user_id] = (
                                endpoint,
                                self._clock() + self._ready_cache_ttl,
                            )
                        return endpoint
                    attrs = await self._inspect(name)
                    if attrs is None:
                        raise BackendError(f"container {name} disappeared while starting")
                    # A crashing DSH (bad patch, bad env) must fail fast, not
                    # sit out the whole startup timeout.
                    if _state_of(attrs) != "running":
                        raise _exited(user_id, attrs)
                    await asyncio.sleep(self._poll_interval)
        except TimeoutError:
            raise LaunchTimeoutError(
                f"DSH for {user_id} did not answer /favicon.svg within {budget:.0f}s"
            ) from None

    async def _is_stale(
        self, attrs: dict[str, Any], role: str, spec: ContainerLaunchSpec
    ) -> bool:
        """True when the stopped shell must be rebuilt rather than started: it pins
        another image, role, or preset, or sits on a network that is gone."""
        labels = _labels_of(attrs)
        pinned_image = (attrs.get("Config") or {}).get("Image")
        if labels.get(ROLE_LABEL) != role or pinned_image != spec.image:
            return True
        if spec.preset_hash and labels.get(PRESET_HASH_LABEL) != spec.preset_hash:
            return True
        # Same tag, new content: the shell still pins the image id it was
        # created from, so compare ids rather than references.
        current = await self._docker(lambda client: client.images.get(spec.image).id)
        if current != attrs.get("Image"):
            return True
        # Bringing the stack down and up builds the network again under a new
        # id, and the daemon refuses to start a shell that keeps the old one,
        # so the network is compared by id, never by name.
        network = self._settings.docker_network
        attached = (_networks_of(attrs).get(network) or {}).get("NetworkID")
        network_id = await self._docker(lambda client: client.networks.get(network).id)
        return attached != network_id

    async def _reserve_capacity(self, *, exclude_user_id: str) -> None:
        managed = await self.list_managed()
        running_containers = [item for item in managed if item.running]
        running_count = len(running_containers)
        limit = self._settings.max_running_containers
        if running_count < limit:
            return

        tracker = self._activity
        if tracker is None:
            raise CapacityError(f"{running_count} containers running, MAX_RUNNING_CONTAINERS={limit}")

        epoch_min = datetime.min.replace(tzinfo=timezone.utc)
        candidates: list[tuple[datetime, str]] = []
        for container in running_containers:
            if container.user_id == exclude_user_id:
                continue
            last = await tracker.last_active(container.user_id)
            rank = last or container.started_at or container.created_at or epoch_min
            if rank.tzinfo is None:
                rank = rank.replace(tzinfo=timezone.utc)
            candidates.append((rank, container.user_id))
        candidates.sort(key=lambda item: (item[0], item[1]))

        saw_disappeared = False
        grace = self._settings.container_stop_timeout_seconds
        for _, uid in candidates:
            if running_count < limit:
                break
            if (
                tracker.active_requests(uid) > 0
                or uid in self._launches
                or uid in self._stopping
                or self._lock(uid).locked()
            ):
                continue

            check = await check_safe_to_sleep(self, tracker, uid)
            if not check.safe:
                if check.outcome is SafeSleepOutcome.NOT_RUNNING:
                    saw_disappeared = True
                    running_count -= 1
                elif check.outcome in (SafeSleepOutcome.BUSY, SafeSleepOutcome.UNKNOWN):
                    logger.log(
                        logging.WARNING if check.outcome is SafeSleepOutcome.UNKNOWN else logging.INFO,
                        "lru skipped container user=%s: %s",
                        uid,
                        check.outcome.value,
                    )
                continue

            before = check.last_active_before

            # Deadlock-free non-blocking per-user lock acquisition: no awaits
            # sit between the lock check and ``lock.acquire()``.
            if uid in self._launches or uid in self._stopping or self._lock(uid).locked():
                continue
            lock = self._lock(uid)
            await lock.acquire()
            try:
                self._stopping[uid] = self._stopping.get(uid, 0) + 1
                try:
                    self.invalidate_ready(uid)
                    if await tracker.last_active(uid) != before or tracker.active_requests(uid) > 0:
                        continue
                    name = container_name(uid)
                    attrs = await self._inspect(name)
                    if attrs is None:
                        saw_disappeared = True
                        running_count -= 1
                        continue
                    _require_managed(attrs, uid, self._settings.docker_network)
                    if _state_of(attrs) != "running":
                        saw_disappeared = True
                        running_count -= 1
                        continue
                    try:
                        await self._docker(
                            lambda client, n=name: client.containers.get(n).stop(timeout=grace),
                            timeout=grace + self._settings.docker_call_timeout_seconds,
                        )
                    except NotFoundError:
                        saw_disappeared = True
                        running_count -= 1
                        continue
                    finally:
                        self.invalidate_ready(uid)
                    await tracker.stopped(uid)
                    self._lru_evictions_total += 1
                    running_count -= 1
                    await safe_record_stop(
                        self._duration, uid, reason="lru_evict", stopped_at=tracker.now()
                    )
                    await record_audit(
                        self._audit,
                        action="container.stop",
                        target=uid,
                        detail=f"reason=lru_evict for_user={exclude_user_id}",
                    )
                    logger.info(
                        "lru evicted idle container user=%s for user=%s",
                        uid,
                        exclude_user_id,
                    )
                finally:
                    remaining = self._stopping.get(uid, 0) - 1
                    if remaining <= 0:
                        self._stopping.pop(uid, None)
                    else:
                        self._stopping[uid] = remaining
            finally:
                lock.release()

        if running_count >= limit and saw_disappeared:
            running_count = sum(1 for item in await self.list_managed() if item.running)
        if running_count >= limit:
            raise CapacityError(f"{running_count} containers running, MAX_RUNNING_CONTAINERS={limit}")

    async def _ensure_volume(self, user_id: str) -> None:
        name = volume_name(user_id)
        labels = {MANAGED_BY_LABEL: MANAGED_BY, USER_LABEL: user_id}

        def job(client: Any) -> None:
            try:
                client.volumes.get(name)
                return
            except NotFound:
                pass
            # Created empty, Docker copies the image's /home/node/.dsh into it
            # with its uid-1000 ownership, so the non-root runtime can write.
            client.volumes.create(name=name, labels=labels)

        await self._docker(job)

    async def _start(self, name: str) -> None:
        await self._docker(lambda client: client.containers.get(name).start())

    async def _remove_shell(self, name: str) -> None:
        try:
            # v=False on purpose: the personal volume outlives every shell, and
            # this way nothing ever deletes a volume. The pinned image declares
            # /home/node/.dsh as its only volume and the personal volume is
            # always mounted there, so no anonymous volume is left behind
            # (the live test checks that premise against the image).
            await self._docker(
                lambda client: client.containers.get(name).remove(v=False, force=False)
            )
        except NotFoundError:
            return
        logger.info("removed container shell name=%s (volume kept)", name)

    # --- plumbing ------------------------------------------------------------

    def _check_user_id(self, user_id: str) -> None:
        if not is_user_id(user_id, max_len=self._settings.max_user_len):
            raise ValueError("user_id must be a DNS-1123 label")

    def _endpoint_of(self, attrs: dict[str, Any]) -> Endpoint:
        name = (attrs.get("Name") or "").lstrip("/")
        # The gateway and the container share DOCKER_NETWORK, so the name is the address.
        return Endpoint(host=name, port=CONTAINER_PORT)

    async def _settle(self, user_id: str) -> None:
        """Let a launch already in flight finish before stop or remove looks at state."""
        task = self._launches.get(user_id)
        if task is None or task.done():
            return
        try:
            await asyncio.shield(task)
        except Exception:  # noqa: BLE001 — whatever became of the launch, the container state decides
            pass

    def _lock(self, user_id: str) -> asyncio.Lock:
        lock = self._locks.get(user_id)
        if lock is None:
            lock = self._locks[user_id] = asyncio.Lock()
        return lock

    def _creation_gate(self) -> asyncio.Lock:
        if self._gate is None:
            self._gate = asyncio.Lock()
        return self._gate

    def _docker_slots(self) -> asyncio.Semaphore:
        if self._slots is None:
            self._slots = asyncio.Semaphore(self._settings.docker_concurrency)
        return self._slots

    async def _inspect(self, name: str) -> dict[str, Any] | None:
        def job(client: Any) -> dict[str, Any] | None:
            try:
                return client.containers.get(name).attrs
            except NotFound:
                return None

        return await self._docker(job)

    async def _docker(self, job: Callable[[Any], T], *, timeout: float | None = None) -> T:
        """Run ``job(client)`` on a worker thread and return its result."""
        call_timeout = self._settings.docker_call_timeout_seconds if timeout is None else timeout
        task = asyncio.create_task(self._bounded(job, call_timeout))
        # Nobody may be left awaiting it (the caller was cancelled), yet its
        # failure must still be observed.
        task.add_done_callback(retrieve_exception)
        return await asyncio.shield(task)

    async def _bounded(self, job: Callable[[Any], T], timeout: float) -> T:
        async with self._docker_slots():
            try:
                # shield above keeps this coroutine — and so the slot — alive
                # until the thread returns, bounded by the client timeout.
                return await asyncio.to_thread(self._run_job, job, timeout)
            except ImageNotFound as exc:
                raise ImageMissingError(_brief(exc)) from exc
            except NotFound as exc:
                raise NotFoundError(_brief(exc)) from exc
            except APIError as exc:
                raise BackendError(f"docker API error: {_brief(exc)}") from exc
            except (DockerException, OSError) as exc:
                raise DockerUnavailableError(_brief(exc)) from exc

    def _run_job(self, job: Callable[[Any], T], timeout: float) -> T:
        """Worker-thread body: one client, one timeout, always closed."""
        client = self._connect(timeout)
        try:
            return job(client)
        finally:
            client.close()
