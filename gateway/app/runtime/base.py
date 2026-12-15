"""Runtime slot: the ``RuntimeBackend`` and ``StateStore`` abstractions.

The proxy, reaper and admin routes call these and never import ``docker``.
Phase 1 ships ``DockerBackend``; Phase 3 reserves ``K8sBackend`` behind the same
interface. Methods are keyed by ``user_id`` rather than ``UserIdentity``
because the reaper only knows container labels, never a logged-in principal.

``StateStore`` is async where a remote store (Redis, Phase 3) is conceivable,
and synchronous for in-flight slots on purpose: the proxy releases a slot in a
``finally`` block, and an ``await`` there can be interrupted by
``CancelledError`` and leak the slot for good.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from app.presets.schemas import ContainerLaunchSpec
from app.redaction import redact_secrets

MANAGED_BY = "openharness"
MANAGED_BY_LABEL = "managed-by"
USER_LABEL = "openharness.user"
ROLE_LABEL = "openharness.role"
CREATED_AT_LABEL = "openharness.created-at"
PRESET_HASH_LABEL = "openharness.preset_hash"
SHELL_ID_LABEL = "openharness.shell-id"
# Helper containers (e.g. read-only volume measurement) carry this label and NEVER
# ``managed-by=openharness``, so ``list_managed`` and the reaper never adopt them.
VOLUME_HELPER_LABEL = "openharness.helper"
VOLUME_HELPER_VALUE = "volume-probe"
CONTAINER_PORT = 3080  # [上游锁定值] DSH Web listens here and rejects 0.0.0.0.
LOG_TAIL_LINES = 2000  # [上游默认配置] launch-token scan window.
DEFAULT_ADMIN_LOG_LINES = 200
MAX_ADMIN_LOG_LINES = 1000
MAX_ADMIN_LOG_BYTES = 128 * 1024
MAX_IN_FLIGHT_PER_USER = 32  # [上游默认上限]
_USER_ID = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")


def is_user_id(value: str, *, max_len: int = 59) -> bool:
    """True for a DNS-1123 label of at most ``max_len`` characters.

    ``user_id`` reaches the runtime already normalized by ``AuthProvider``; the
    backends re-check it because it becomes a container, volume and DNS name.
    """
    return 1 <= len(value) <= max_len and _USER_ID.fullmatch(value) is not None


def container_name(user_id: str) -> str:
    return f"dsh-user-{user_id}"


def volume_name(user_id: str) -> str:
    return f"dsh-home-{user_id}"


def user_prefix(user_id: str) -> str:
    """Path prefix a user's DSH is served under (ADR-002)."""
    return f"/u/{user_id}/"


class BackendError(Exception):
    """Runtime backend failure. Messages never carry tokens, keys or log text."""


class NotFoundError(BackendError):
    """The named container or volume does not exist."""


class ImageMissingError(BackendError):
    """The preset's image is not present on the engine (no pull is attempted)."""


class DockerUnavailableError(BackendError):
    """The engine or socket-proxy is unreachable, or a call timed out."""


class UnmanagedContainerError(BackendError):
    """Something else owns the container name this user would use."""


class CapacityError(BackendError):
    """``MAX_RUNNING_CONTAINERS`` running containers already occupy the host."""


class MissingSecretError(BackendError):
    """An environment variable named by the launch spec is unset in the gateway."""


class ContainerStillRunningError(BackendError):
    """``remove()`` was asked to delete a running container."""


class ContainerExitedError(BackendError):
    """The container stopped before DSH answered the readiness probe."""

    def __init__(self, user_id: str, exit_code: int) -> None:
        super().__init__(f"container for {user_id} exited with code {exit_code} before it was ready")
        self.user_id = user_id
        self.exit_code = exit_code


class LaunchTimeoutError(BackendError):
    """DSH did not answer ``GET /favicon.svg`` within the startup timeout."""


class ContainerShellExistsError(BackendError):
    """Refused to delete a volume while a running or stopped container shell exists."""


class UnmanagedVolumeError(BackendError):
    """Refused to inspect or delete a volume not managed by openharness for that user."""


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Where the gateway dials one user's DSH.

    ``authority`` is the dial address: HTTP keeps the browser's ``Host``, while
    the WebSocket channel handshakes with this one (see the DSH proxy contract).
    """

    host: str
    port: int

    @property
    def authority(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def base_url(self) -> str:
        # An IPv6 loopback (::1) only parses inside brackets.
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"


@dataclass(frozen=True, slots=True)
class ManagedContainer:
    """One container carrying the ``managed-by`` label, as the reaper sees it."""

    user_id: str
    name: str
    container_id: str
    state: str
    image: str
    role: str | None
    created_at: datetime | None
    finished_at: datetime | None
    exit_code: int
    preset_hash: str | None = None
    started_at: datetime | None = None
    skills_release: str | None = None

    @property
    def running(self) -> bool:
        return self.state == "running"


@dataclass(frozen=True, slots=True)
class ContainerNetworkIdentity:
    """Running container identity resolved from the engine for internal endpoint auth."""

    user_id: str
    ip_address: str
    role: str | None
    shell_id: str | None
    source_type: str = "user"


@dataclass(frozen=True, slots=True)
class ManagedVolume:
    """One personal volume managed by this backend (``dsh-home-<uid>``)."""

    user_id: str
    name: str
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class VolumeMeasurement:
    """Size and filesystem capacity reported by the read-only volume probe."""

    user_id: str
    volume_name: str
    bytes_used: int
    file_count: int
    fs_total_bytes: int | None
    fs_free_bytes: int | None
    scan_ms: int


class StateStore(ABC):
    """Per-user runtime state: activity clock and in-flight request slots."""

    @abstractmethod
    async def touch(self, user_id: str) -> None:
        """Mark ``user_id`` active now."""

    @abstractmethod
    async def last_active(self, user_id: str) -> datetime | None:
        """Last ``touch`` for ``user_id``, or ``None`` when never seen."""

    @abstractmethod
    async def forget(self, user_id: str) -> None:
        """Drop the activity record (container shell removed)."""

    @abstractmethod
    def try_acquire(self, user_id: str) -> bool:
        """Take one in-flight slot; ``False`` when the user is at the limit."""

    @abstractmethod
    def release(self, user_id: str) -> None:
        """Return one blocking request slot. Synchronous on purpose — see the module docstring."""

    @abstractmethod
    def convert_to_stream(self, user_id: str) -> None:
        """Move one slot from blocking requests to long-lived streams (no-op if none)."""

    @abstractmethod
    def release_stream(self, user_id: str) -> None:
        """Return one long-lived stream slot. Synchronous on purpose — see the module docstring."""

    @abstractmethod
    def active_requests(self, user_id: str) -> int:
        """Blocking (non-persistent) request slots currently held for ``user_id``."""

    @abstractmethod
    def open_streams(self, user_id: str) -> int:
        """Persistent WebSocket / SSE stream slots currently held for ``user_id``."""

    @abstractmethod
    def in_flight(self, user_id: str) -> int:
        """Total concurrent slots (active requests + open streams) held for ``user_id``."""


class InMemoryStateStore(StateStore):
    """Process-local store. Phase 1 runs one worker, so this is the whole state."""

    def __init__(
        self,
        *,
        in_flight_limit: int = MAX_IN_FLIGHT_PER_USER,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if in_flight_limit < 1:
            raise ValueError("in_flight_limit must be >= 1")
        self._limit = in_flight_limit
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._active: dict[str, datetime] = {}
        self._in_flight: dict[str, int] = {}
        self._streams: dict[str, int] = {}

    async def touch(self, user_id: str) -> None:
        self._active[user_id] = self._clock()

    async def last_active(self, user_id: str) -> datetime | None:
        return self._active.get(user_id)

    async def forget(self, user_id: str) -> None:
        self._active.pop(user_id, None)

    def try_acquire(self, user_id: str) -> bool:
        used = self._in_flight.get(user_id, 0) + self._streams.get(user_id, 0)
        if used >= self._limit:
            return False
        self._in_flight[user_id] = self._in_flight.get(user_id, 0) + 1
        return True

    def release(self, user_id: str) -> None:
        # Never negative: an extra release is a caller bug and must not turn
        # into free slots, but it also must not raise from inside a ``finally``.
        used = self._in_flight.get(user_id, 0)
        if used <= 1:
            self._in_flight.pop(user_id, None)
        else:
            self._in_flight[user_id] = used - 1

    def convert_to_stream(self, user_id: str) -> None:
        used = self._in_flight.get(user_id, 0)
        if used <= 0:
            return
        if used == 1:
            self._in_flight.pop(user_id, None)
        else:
            self._in_flight[user_id] = used - 1
        self._streams[user_id] = self._streams.get(user_id, 0) + 1

    def release_stream(self, user_id: str) -> None:
        used = self._streams.get(user_id, 0)
        if used <= 1:
            self._streams.pop(user_id, None)
        else:
            self._streams[user_id] = used - 1

    def active_requests(self, user_id: str) -> int:
        return self._in_flight.get(user_id, 0)

    def open_streams(self, user_id: str) -> int:
        return self._streams.get(user_id, 0)

    def in_flight(self, user_id: str) -> int:
        return self._in_flight.get(user_id, 0) + self._streams.get(user_id, 0)


class RuntimeBackend(ABC):
    """Scheduling slot. Hides Docker (phase 1) or Kubernetes (phase 2).

    Guarantees every implementation must keep:
    - ``ensure_running`` returns only after DSH answers ``/favicon.svg`` and is
      safe to call concurrently: one launch per user, others join it.
    - ``stop`` and ``remove`` never delete the personal volume.
    - Only containers this backend manages are ever started, stopped or removed.
    """

    @abstractmethod
    async def ensure_running(
        self, user_id: str, *, role: str, spec: ContainerLaunchSpec
    ) -> Endpoint:
        """Return a ready endpoint, creating, starting or reusing the container."""

    @abstractmethod
    async def get_endpoint(self, user_id: str) -> Endpoint | None:
        """Endpoint of the user's running container, or ``None``. Never launches."""

    @abstractmethod
    async def get_ready_endpoint(self, user_id: str) -> Endpoint | None:
        """Endpoint of the user's ready service, or ``None``. Never launches or waits for startup."""

    async def get_container_identity(self, user_id: str) -> ContainerNetworkIdentity | None:
        """Running container network IP and labels for internal endpoint verification."""
        return None

    def invalidate_ready(self, user_id: str) -> None:
        """Drop any cached readiness entry for ``user_id`` (optional optimization)."""
        return None

    @abstractmethod
    async def read_tail_logs(self, user_id: str, lines: int = LOG_TAIL_LINES) -> str:
        """Last ``lines`` log lines (capped at ``LOG_TAIL_LINES``).

        The text contains the launch token: callers pass it to
        ``token_extractor`` and must not log it.
        """

    async def read_redacted_tail_logs(
        self,
        user_id: str,
        lines: int = DEFAULT_ADMIN_LOG_LINES,
        *,
        max_bytes: int = MAX_ADMIN_LOG_BYTES,
    ) -> tuple[str, bool]:
        """Read tail logs, scrub secrets, and enforce a UTF-8 byte cap.

        Returns ``(clean_text, truncated)``. Routes call this instead of
        ``read_tail_logs`` so raw launch tokens and cookies never reach them.
        """
        bounded_lines = max(1, min(lines, MAX_ADMIN_LOG_LINES, LOG_TAIL_LINES))
        raw = await self.read_tail_logs(user_id, lines=bounded_lines)
        cleaned = redact_secrets(raw)
        encoded = cleaned.encode("utf-8")
        if len(encoded) <= max_bytes:
            return cleaned, False
        tail_bytes = encoded[-max_bytes:]
        # Avoid breaking a multi-byte UTF-8 sequence at the cut boundary and
        # drop any partial leading line so output starts at a clean line boundary.
        decoded = tail_bytes.decode("utf-8", errors="ignore")
        if "\n" in decoded:
            decoded = decoded.split("\n", 1)[1]
        return decoded, True

    @abstractmethod
    async def stop(self, user_id: str) -> None:
        """Stop the container, keeping its volume. A stopped or missing container is fine."""

    @abstractmethod
    async def remove(self, user_id: str) -> None:
        """Delete the stopped container shell, keeping its volume."""

    @abstractmethod
    async def list_managed(self) -> list[ManagedContainer]:
        """Every container this backend manages, running or not."""

    async def list_managed_volumes(self) -> list[ManagedVolume]:
        """Every personal volume ``dsh-home-<uid>`` managed by this backend."""
        raise NotImplementedError

    async def measure_volume(
        self, user_id: str, *, image: str, timeout: float = 30.0
    ) -> VolumeMeasurement:
        """Measure personal volume byte usage via a read-only throwaway helper."""
        raise NotImplementedError

    async def delete_volume(self, user_id: str) -> None:
        """The ONLY controlled method allowed to delete ``dsh-home-<uid>``."""
        raise NotImplementedError

    @abstractmethod
    async def ping(self) -> None:
        """Reachability check behind ``/readyz``. Must bound itself in time."""

    async def aclose(self) -> None:
        """Release client resources when the app shuts down."""
        return None
