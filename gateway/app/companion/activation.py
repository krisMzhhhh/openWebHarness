"""Short-lived desktop launch grants. Only the opaque handle goes into the URI."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Activation:
    user_id: str
    session: str = field(repr=False)
    code: str | None = field(repr=False)
    expires: float


class ActivationStore:
    """Single worker: no await between checking and consuming a grant."""

    ttl = 120

    def __init__(self) -> None:
        self._pending: dict[str, Activation] = {}

    def cancel(self, user_id: str) -> None:
        now = time.monotonic()
        self._pending = {
            key: value for key, value in self._pending.items()
            if value.user_id != user_id and value.expires > now
        }

    def create(self, user_id: str, session: str, *, pair: bool) -> tuple[str, str | None]:
        self.cancel(user_id)
        handle = secrets.token_urlsafe(32)
        code = f"{secrets.randbelow(1_000_000):06d}" if pair else None
        self._pending[handle] = Activation(user_id, session, code, time.monotonic() + self.ttl)
        return handle, code

    def owner(self, handle: str) -> str | None:
        grant = self._pending.get(handle)
        return grant.user_id if grant and grant.expires > time.monotonic() else None

    def consume(self, handle: str, code: str | None) -> Activation | None:
        # Even a wrong code spends the grant: no repeated guesses.
        grant = self._pending.pop(handle, None)
        if grant is None or grant.expires <= time.monotonic():
            return None
        if grant.code is None:
            return grant if code is None else None
        if code and code.isascii() and secrets.compare_digest(code, grant.code):
            return grant
        return None
