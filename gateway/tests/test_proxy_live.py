"""Layer-5 live test against a real DSH container + real uvicorn gateway (opt-in).

Run manually when Docker + ``openharness-dsh:dsh-v0.2.2-rc.5`` are available::

    OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_proxy_live.py -s -v

Everything it creates is named ``l5live-*`` and cleaned up afterwards.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import socket
from collections.abc import Iterator
from pathlib import Path

import docker
import httpx
import pytest
import uvicorn
from docker.errors import DockerException, ImageNotFound, NotFound
from websockets.asyncio.client import connect as ws_connect

from app.auth.base import AuthProvider, UserIdentity
from app.config import Settings
from app.db.database import create_database
from app.main import create_app
from app.presets.injector import PresetInjector
from app.presets.manager import PresetManager
from app.runtime.base import (
    MANAGED_BY,
    USER_LABEL,
    InMemoryStateStore,
    container_name,
    volume_name,
)
from app.runtime.docker_backend import DockerBackend

pytestmark = pytest.mark.skipif(
    not os.environ.get("OPENHARNESS_LIVE_DOCKER"),
    reason="starts real containers; set OPENHARNESS_LIVE_DOCKER=1 to run",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
USER_ID = "l5live-a"


class _LiveAuth(AuthProvider):
    def __init__(self) -> None:
        self.identity = UserIdentity(USER_ID, USER_ID, "default", False)

    async def authenticate(self, username: str, password: str) -> UserIdentity | None:
        if username == USER_ID and password == "live-pass":
            return self.identity
        return None

    async def get_identity(self, user_id: str) -> UserIdentity | None:
        return self.identity if user_id == USER_ID else None


def _is_ours(container: object, user_id: str) -> bool:
    labels = getattr(container, "attrs", {}).get("Config", {}).get("Labels") or {}
    return labels.get("managed-by") == MANAGED_BY and labels.get(USER_LABEL) == user_id


def _cleanup(client: docker.DockerClient) -> None:
    try:
        container = client.containers.get(container_name(USER_ID))
        if _is_ours(container, USER_ID):
            container.remove(force=True, v=True)
    except NotFound:
        pass
    try:
        volume = client.volumes.get(volume_name(USER_ID))
        if (volume.attrs.get("Labels") or {}).get("managed-by") == MANAGED_BY:
            volume.remove(force=True)
    except NotFound:
        pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def live_docker() -> Iterator[docker.DockerClient]:
    try:
        client = docker.from_env(timeout=30)
        client.ping()
    except DockerException as exc:
        pytest.skip(f"Docker engine unreachable: {exc}")
    try:
        client.images.get(IMAGE)
    except ImageNotFound:
        pytest.skip(f"{IMAGE} is not built (see docker/dsh/Dockerfile)")
    if not (REPO_ROOT / "data" / "presets" / "default" / "preset.yaml").is_file():
        pytest.skip("data/presets/default/preset.yaml is missing")
    _cleanup(client)
    yield client
    _cleanup(client)
    client.close()


async def test_end_to_end_gateway_proxy_against_real_dsh(
    live_docker: docker.DockerClient, tmp_path: Path
) -> None:
    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    settings = Settings(
        data_dir=tmp_path,
        presets_dir=REPO_ROOT / "data" / "presets",
        allow_insecure_cookies=True,
        container_start_timeout_seconds=120,
        public_origin=origin,
    )
    db = create_database(f"sqlite+aiosqlite:///{(tmp_path / 'live.db').as_posix()}")
    store = InMemoryStateStore()
    backend = DockerBackend(settings, secrets=lambda _name: "sk-live-dummy")
    injector = PresetInjector(
        PresetManager(REPO_ROOT / "data" / "presets"), tmp_path / "rendered"
    )
    app = create_app(
        settings,
        database=db,
        auth=_LiveAuth(),
        runtime=backend,
        state_store=store,
        preset_injector=injector,
    )

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    serve_task = asyncio.create_task(server.serve())
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        async with httpx.AsyncClient(
            base_url=origin, trust_env=False, timeout=30.0
        ) as client:
            login = await client.post(
                "/login",
                json={"username": USER_ID, "password": "live-pass"},
                headers={"origin": origin},
            )
            assert login.status_code == 200
            cookie_val = client.cookies.get(settings.effective_cookie_name)
            assert cookie_val is not None

            launching = await client.get("/")
            assert launching.status_code == 200
            assert "/api/me/container/launch" in launching.text

            launched = await client.post(
                "/api/me/container/launch", headers={"origin": origin}
            )
            assert launched.status_code == 200
            assert launched.json()["ready"] is True

            root = await client.get(f"/u/{USER_ID}/")
            assert root.status_code == 200
            assert "dsh-auth-" not in root.headers.get("set-cookie", "").lower()

            match = re.search(r'(?:href|src)=["\'](?P<rel>[^"\']*plugins/\?\?[^"\']+)["\']', root.text)
            if match:
                rel = html.unescape(match.group("rel")).replace("\\/", "/")
                qq_url = rel if rel.startswith(f"/u/{USER_ID}/") else f"/u/{USER_ID}/" + rel.lstrip("./")
            else:
                qq_url = f"/u/{USER_ID}/plugins/??@deepseek-ai/dsh-client-ui-theme/client.js"
            qq_resp = await client.get(qq_url)
            assert qq_resp.status_code == 200

            rpc = await client.post(
                f"/u/{USER_ID}/api/session/list",
                json={
                    "type": "client-request",
                    "rpcId": "l5-live-probe",
                    "method": "session/list",
                    "payload": {"args": {"_request": {}}},
                },
                headers={"origin": origin},
            )
            assert rpc.status_code == 200
            assert rpc.json().get("result", {}).get("ok") is True

            async with ws_connect(
                f"ws://127.0.0.1:{port}/u/{USER_ID}/api/remote.mux",
                additional_headers={
                    "Cookie": f"{settings.effective_cookie_name}={cookie_val}",
                    "Origin": origin,
                },
                proxy=None,
            ) as ws:
                assert store.in_flight(USER_ID) == 1
                await ws.send(json.dumps({"type": "ping"}))

        await asyncio.sleep(0.05)
        assert store.in_flight(USER_ID) == 0
    finally:
        server.should_exit = True
        await serve_task
        await db.dispose()
