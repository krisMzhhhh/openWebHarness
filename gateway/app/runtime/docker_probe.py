"""Docker reachability probe behind ``/readyz``.

``routes/`` must never import ``docker`` (AGENTS.md red line 2), so the
default probe lives here and the composition root injects it as
``app.state.docker_ping``. ``DockerBackend`` reuses it as its ``ping``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial


def ping_docker(call_timeout: float, base_url: str | None = None) -> None:
    """Blocking docker-py ping of the engine / socket-proxy (runs in a thread).

    ``base_url`` is ``DOCKER_HOST``; ``None`` leaves the choice to docker-py
    (``DOCKER_HOST`` from the process environment, else the engine's default
    socket or named pipe).
    """
    import docker

    # The client-side timeout is what ends the thread when the socket hangs:
    # asyncio can stop waiting for the thread, but cannot cancel it.
    client = (
        docker.from_env(timeout=call_timeout)
        if base_url is None
        else docker.DockerClient(base_url=base_url, timeout=call_timeout)
    )
    try:
        if not client.ping():
            raise RuntimeError("docker ping returned false")
    finally:
        client.close()


def retrieve_exception(task: asyncio.Task[object]) -> None:
    """Mark a finished task's exception as seen.

    For tasks that outlive their callers (a shielded ping or docker call), this
    keeps an exception nobody awaited from surfacing as a warning at GC time.
    """
    if not task.cancelled():
        task.exception()


class DockerProbe:
    """Ping Docker from a worker thread — bounded, and shared by concurrent callers.

    - ``asyncio.to_thread`` keeps docker-py off the event loop (red line 3).
    - The docker-py call carries its own timeout, so the thread always ends.
    - One ping at a time: concurrent callers join the in-flight ping rather
      than each parking a thread in the default executor, which also runs
      password hashing and Docker operations.
    """

    def __init__(
        self,
        *,
        call_timeout: float,
        ping: Callable[[], None] | None = None,
        base_url: str | None = None,
    ) -> None:
        self._ping = ping if ping is not None else partial(ping_docker, call_timeout, base_url)
        self._in_flight: asyncio.Task[None] | None = None

    async def __call__(self) -> None:
        task = self._in_flight
        if task is None or task.done():
            task = asyncio.create_task(self._ping_in_thread())
            # It outlives callers that hit their own deadline; never leave its
            # exception unretrieved.
            task.add_done_callback(retrieve_exception)
            self._in_flight = task
        # shield: a caller timing out must not cancel the ping others await.
        await asyncio.shield(task)

    async def _ping_in_thread(self) -> None:
        await asyncio.to_thread(self._ping)
