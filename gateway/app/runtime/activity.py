"""Activity clock and the Fail-Closed ``session/list`` probe behind the reaper.

The proxy layer already stamps activity through ``StateStore.touch`` — on
every HTTP chunk and in both WebSocket directions — and holds one in-flight
slot per request for as long as it runs. This module adds what the reaper
needs on top of that clock:

- ``SessionProbe`` asks DSH whether any session still runs a task.
- ``ActivityTracker`` turns clock, in-flight slots and that answer into one
  "may this container sleep?" decision, and counts the probes that said no.

Fail-Closed is the rule throughout: only an explicit, well-formed "nothing is
running" counts as idle. Anything else — a running session, ``result.ok``
false, a timeout, a shape the parser does not know — keeps the container up
for this round. A user who submitted a long task and closed the tab is never
killed; the price of a wrong answer is only a container that sleeps later.

Nothing here imports ``docker`` or ``app.proxy``: cookies come from any object
shaped like ``CookieIssuer`` (``HandshakeManager`` is one).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Protocol

import httpx

from app.runtime.base import Endpoint, StateStore

PROBE_TIMEOUT_SECONDS = 5.0  # [上游默认配置]
SESSION_LIST_PATH = "/api/session/list"
# ``_request`` is mandatory: without it DSH still answers HTTP 200, only with
# ``result.ok: false`` (see PIT-002).
SESSION_LIST_BODY = json.dumps(
    {
        "type": "client-request",
        "rpcId": "openharness-probe",
        "method": "session/list",
        "payload": {"args": {"_request": {}}},
    }
).encode("utf-8")


def parse_session_list(payload: object) -> bool | None:
    """Read a ``session/list`` envelope: ``True`` idle, ``False`` busy, ``None`` unknown.

    Idle means every session explicitly says ``running: false``; an empty list
    qualifies. One ``running: true`` is busy. Everything the parser does not
    recognise — ``result.ok`` not exactly ``True``, a missing ``items`` list, a
    session without a boolean ``running`` — is unknown, and the caller treats
    unknown exactly like busy.
    """
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if not isinstance(result, dict) or result.get("ok") is not True:
        return None
    value = result.get("value")
    if not isinstance(value, dict):
        return None
    items = value.get("items")
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            return None
        running = item.get("running")
        if not isinstance(running, bool):
            return None
        if running:
            return False
    return True


class CookieIssuer(Protocol):
    """The slice of ``HandshakeManager`` the probe needs: server-side ``dsh-auth-*`` cookies."""

    async def get_cookie(
        self,
        user_id: str,
        endpoint: Endpoint,
        authority_host: str,
        proto: str,
        *,
        stale_cookie: str | None = None,
    ) -> str:
        """Cookies for ``authority_host``, handshaking first when nothing is cached."""

    def invalidate_entry(
        self, user_id: str, dial_authority: str, authority_host: str, proto: str
    ) -> None:
        """Drop one cached entry."""

    def invalidate(self, user_id: str) -> None:
        """Drop every cached entry of ``user_id``."""


class SessionProbe:
    """``POST /api/session/list`` against one user's DSH, bounded in total to ``timeout``.

    DSH binds ``dsh-auth-*`` cookies to the ``Host`` they were issued for, and
    a background probe has no browser ``Host`` to present. Like the WebSocket
    channel, it handshakes and asks with the container's own dial address.
    """

    def __init__(
        self,
        cookies: CookieIssuer,
        *,
        proto: str = "http",
        timeout: float = PROBE_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        self._cookies = cookies
        self._proto = proto
        self._timeout = timeout
        self._owns_client = client is None
        # trust_env=False: a developer machine's HTTP proxy has no business
        # between the gateway and its own containers.
        self._client = client if client is not None else httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(timeout)
        )

    @property
    def proto(self) -> str:
        return self._proto

    @property
    def timeout(self) -> float:
        return self._timeout

    @property
    def closed(self) -> bool:
        """True once this probe's HTTP client has been closed."""
        return self._client.is_closed

    async def probe(self, user_id: str, endpoint: Endpoint) -> bool | None:
        """Ask whether a task is running: ``True`` no, ``False`` yes, ``None`` could not tell."""
        authority = endpoint.authority
        try:
            async with asyncio.timeout(self._timeout):
                cookie = await self._cookies.get_cookie(
                    user_id, endpoint, authority, self._proto
                )
                response = await self._client.post(
                    f"{endpoint.base_url}{SESSION_LIST_PATH}",
                    content=SESSION_LIST_BODY,
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": cookie,
                        "Host": authority,
                        "X-Forwarded-Host": authority,
                        "X-Forwarded-Proto": self._proto,
                    },
                )
                if response.status_code != 200:
                    if response.status_code == 401:
                        # The cookie went stale, typically after a container
                        # restart. Drop it so the next probe handshakes again.
                        self._cookies.invalidate_entry(user_id, authority, authority, self._proto)
                    return None
                payload = response.json()
        except Exception:  # noqa: BLE001 — Fail-Closed: no answer, whatever the cause, is not idle
            return None
        return parse_session_list(payload)

    def forget(self, user_id: str) -> None:
        """Call after the container stopped: its cookies are stale, its next start mints new ones."""
        self._cookies.invalidate(user_id)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class IdleVerdict(Enum):
    """Outcome of ``ActivityTracker.confirm_idle``. Only ``IDLE`` lets a container sleep."""

    IDLE = "idle"  # nothing in flight, no session running, no activity during the probe
    BUSY = "busy"  # session/list reports a running task
    UNKNOWN = "unknown"  # the probe could not tell: timeout, error, unknown shape
    IN_FLIGHT = "in_flight"  # a request holds a slot
    CHANGED = "changed"  # activity arrived while the probe ran

    @property
    def idle(self) -> bool:
        return self is IdleVerdict.IDLE


@dataclass(frozen=True, slots=True)
class ProbeNote:
    """The last probe answer for one user, for the ops view."""

    at: datetime
    verdict: bool | None


class ActivityTracker:
    """Answers "may this container sleep?" from the clock, in-flight slots and ``session/list``.

    The clock must be the one ``store`` stamps with: the tracker compares its
    own ``now()`` against the store's ``last_active`` values.
    """

    def __init__(
        self,
        store: StateStore,
        probe: SessionProbe,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._probe = probe
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._probes = 0
        self._busy = 0
        self._unknown = 0
        self._notes: dict[str, ProbeNote] = {}

    def now(self) -> datetime:
        return self._clock()

    def active_requests(self, user_id: str) -> int:
        return self._store.active_requests(user_id)

    def open_streams(self, user_id: str) -> int:
        return self._store.open_streams(user_id)

    def in_flight(self, user_id: str) -> int:
        return self._store.in_flight(user_id)

    async def last_active(self, user_id: str) -> datetime | None:
        return await self._store.last_active(user_id)

    async def idle_for(self, user_id: str) -> timedelta | None:
        """How long ago ``user_id`` was last active; ``None`` when never seen by this process."""
        last = await self._store.last_active(user_id)
        return None if last is None else self.now() - last

    async def adopt(self, user_id: str) -> None:
        """Start the activity clock for a container this process has not seen.

        After a gateway restart nothing is known about a container's recent
        traffic. Starting its window now is the safe reading: a container that
        was busy a minute ago gets the full idle period, and one that has been
        quiet for hours sleeps one period later than it might have.
        """
        await self._store.touch(user_id)

    async def confirm_idle(self, user_id: str, endpoint: Endpoint) -> IdleVerdict:
        """Decide whether the container behind ``endpoint`` may sleep now."""
        before = await self._store.last_active(user_id)
        if self._store.active_requests(user_id) > 0:
            return IdleVerdict.IN_FLIGHT
        verdict = await self._probe.probe(user_id, endpoint)
        self._probes += 1
        self._notes[user_id] = ProbeNote(self.now(), verdict)
        if verdict is False:
            self._busy += 1
        elif verdict is None:
            self._unknown += 1
        # The probe may have taken seconds. A request that arrived meanwhile
        # makes the answer stale, so the clock and the slots decide again.
        if (
            await self._store.last_active(user_id) != before
            or self._store.active_requests(user_id) > 0
        ):
            return IdleVerdict.CHANGED
        if verdict is True:
            return IdleVerdict.IDLE
        return IdleVerdict.BUSY if verdict is False else IdleVerdict.UNKNOWN

    async def stopped(self, user_id: str) -> None:
        """Bookkeeping once the container was put to sleep."""
        self._probe.forget(user_id)

    async def removed(self, user_id: str) -> None:
        """Bookkeeping once the shell is gone: stale cookies, clock and probe note dropped."""
        self._probe.forget(user_id)
        self._notes.pop(user_id, None)
        await self._store.forget(user_id)

    def last_probe(self, user_id: str) -> ProbeNote | None:
        return self._notes.get(user_id)

    def snapshot(self) -> dict[str, object]:
        """Probe counters for the ops view. ``probe_skips`` is the count the layer card asks for."""
        return {
            "probes": self._probes,
            "probe_skips": self._busy + self._unknown,
            "skips_busy": self._busy,
            "skips_unknown": self._unknown,
        }


def verdict_name(verdict: bool | None) -> str:
    """``"idle"`` / ``"busy"`` / ``"unknown"`` for a ``ProbeNote`` value."""
    if verdict is True:
        return IdleVerdict.IDLE.value
    if verdict is False:
        return IdleVerdict.BUSY.value
    return IdleVerdict.UNKNOWN.value
