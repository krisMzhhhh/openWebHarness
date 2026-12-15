"""Layer-12b acceptance: preset editor, immutable releases, rollback, and upstream guards."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError

from app.config import Settings
from app.llm_proxy import LlmProxyService, UpstreamConfigError
from app.main import create_app
from app.presets.fs import write_atomic
from app.presets.injector import PresetInjector, render_cordis_patch
from app.presets.manager import PresetManager
from app.presets.schemas import LlmProviderSpec
from app.presets.store import PresetEditError, PresetStore, validate_skill_markdown
from app.runtime.base import PRESET_HASH_LABEL, ROLE_LABEL, BackendError
from app.runtime.docker_backend import DockerBackend
from tests._identity_fixtures import id_number_for
from tests.test_reaper import (
    ADMIN_PASSWORD,
    BOB_PASSWORD,
    ORIGIN,
    Apps,
    Clock,
    FakeRuntime,
    apps,
    create,
    login,
    running,
    settings as reaper_settings,
    two_role_presets,
)

pytestmark = pytest.mark.usefixtures("named_test_accounts")


def _valid_skill(name: str, body: str = "# Guide\nUse carefully.\n") -> str:
    return f'---\nname: {name}\ndescription: "Skill {name}"\n---\n\n{body}'


def _edit_payload(
    *,
    display_name: str = "Updated Default",
    description: str = "Edited via console",
    llm_display_name: str = "LAN Model Gateway v2",
    default_model: str = "deepseek-r1",
    models: list[dict[str, Any]] | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
    skills: list[dict[str, str]] | None = None,
    note: str = "release test",
) -> dict[str, Any]:
    return {
        "display_name": display_name,
        "description": description,
        "llm_display_name": llm_display_name,
        "default_model": default_model,
        "models": models
        if models is not None
        else [
            {
                "id": "deepseek-v3",
                "name": "DeepSeek V3",
                "context_window": 65536,
                "max_tokens": 8192,
            },
            {
                "id": "deepseek-r1",
                "name": "DeepSeek R1",
                "context_window": 65536,
                "max_tokens": 16384,
            },
        ],
        "mcp_servers": mcp_servers
        if mcp_servers is not None
        else [
            {
                "name": "lan-kb",
                "transport": "streamable-http",
                "url": "http://mcp-kb.internal:8080/mcp",
                "headers": {"X-OpenHarness-Role": "default"},
            }
        ],
        "skills": skills
        if skills is not None
        else [{"name": "coding", "content": _valid_skill("coding")}],
        "note": note,
    }


# --- security guards on api_key_env & base_url ---------------------------------------


@pytest.mark.parametrize(
    "bad_env",
    ["BOOTSTRAP_ADMIN_PASSWORD", "GATEWAY_SECRET", "PATH", "OPENAI_API_KEY"],
)
def test_schema_rejects_disallowed_llm_api_key_env(bad_env: str) -> None:
    with pytest.raises(ValidationError, match="OPENHARNESS_LLM_|LLM_API_KEY"):
        LlmProviderSpec(
            route="lan",
            display_name="LAN",
            api="openai-completions",
            base_url="http://llm-gateway.internal:8000/v1",
            api_key_env=bad_env,
            models=[{"id": "m1", "name": "M1", "context_window": 1000, "max_tokens": 200}],
        )


@pytest.mark.parametrize("good_env", ["OPENHARNESS_LLM_SUBKEY", "LLM_API_KEY", "LLM_API_KEY_TEAM"])
def test_schema_accepts_dedicated_llm_api_key_env(good_env: str) -> None:
    spec = LlmProviderSpec(
        route="lan",
        display_name="LAN",
        api="openai-completions",
        base_url="http://llm-gateway.internal:8000/v1",
        api_key_env=good_env,
        models=[{"id": "m1", "name": "M1", "context_window": 1000, "max_tokens": 200}],
    )
    assert spec.api_key_env == good_env


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://docker-socket-proxy:2375",
        "http://docker-socket-proxy:8000/v1",
        "http://gateway:8080/internal/llm/v1",
        "http://10.0.0.5:2375/containers/json",
        "https://10.0.0.5:2376/v1",
    ],
)
def test_schema_rejects_control_plane_base_url(bad_url: str) -> None:
    with pytest.raises(ValidationError, match="control-plane"):
        LlmProviderSpec(
            route="lan",
            display_name="LAN",
            api="openai-completions",
            base_url=bad_url,
            api_key_env="OPENHARNESS_LLM_SUBKEY",
            models=[{"id": "m1", "name": "M1", "context_window": 1000, "max_tokens": 200}],
        )


async def test_llm_proxy_resolve_upstream_enforces_host_and_env_guards_at_runtime(
    tmp_path: Path,
) -> None:
    presets_dir = tmp_path / "presets"
    role_dir = presets_dir / "custom"
    (role_dir / "skills").mkdir(parents=True)
    # Write raw YAML bypassing schema validation at author time (e.g. legacy file on disk).
    (role_dir / "preset.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "custom",
                "display_name": "Custom",
                "image": "openharness-dsh:test",
                "skills_dir": "skills",
                "llm": {
                    "route": "lan",
                    "display_name": "LAN",
                    "api": "openai-completions",
                    "base_url": "http://sockproxy.local:9999/v1",
                    "api_key_env": "OPENHARNESS_LLM_SUBKEY",
                    "models": [
                        {"id": "m1", "name": "M1", "context_window": 1024, "max_tokens": 256}
                    ],
                },
                "default_provider": "lan",
                "default_model": "m1",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    cfg = Settings(
        data_dir=tmp_path,
        allow_insecure_cookies=True,
        docker_host="tcp://sockproxy.local:2375",
        internal_gateway_url="http://gw-alias.local:8081",
    )
    proxy = LlmProxyService(
        cfg,
        None,
        PresetManager(presets_dir),
        b"0" * 32,
        httpx.AsyncClient(),
        secrets=lambda key: "secret" if key in {"OPENHARNESS_LLM_SUBKEY", "BOOTSTRAP_ADMIN_PASSWORD"} else None,
    )
    try:
        with pytest.raises(UpstreamConfigError, match="base_url cannot target"):
            await proxy._resolve_upstream("custom")

        # Also block internal_gateway_url netloc while allowing another port on the same host.
        (role_dir / "preset.yaml").write_text(
            (role_dir / "preset.yaml")
            .read_text(encoding="utf-8")
            .replace("http://sockproxy.local:9999/v1", "http://gw-alias.local:8081/v1"),
            encoding="utf-8",
        )
        proxy._preset_cache.clear()
        with pytest.raises(UpstreamConfigError, match="base_url cannot target"):
            await proxy._resolve_upstream("custom")

        # Manually slip a non-LLM env name past YAML: _resolve_upstream still refuses it.
        (role_dir / "preset.yaml").write_text(
            (role_dir / "preset.yaml")
            .read_text(encoding="utf-8")
            .replace("http://gw-alias.local:8081/v1", "http://llm.internal:8000/v1")
            .replace("OPENHARNESS_LLM_SUBKEY", "BOOTSTRAP_ADMIN_PASSWORD"),
            encoding="utf-8",
        )
        proxy._preset_cache.clear()
        with pytest.raises(UpstreamConfigError, match="failed to load preset|disallowed"):
            await proxy._resolve_upstream("custom")
    finally:
        await proxy._http.aclose()


# --- publish, immutable snapshots, rollback, and RBAC ---------------------------------


async def test_only_unmounted_historical_snapshots_can_be_deleted(apps: Apps) -> None:
    h = apps()
    endpoint = "/api/admin/presets/default"
    releases = f"{endpoint}/releases"
    root = h.app.state.preset_store.manager.presets_dir / "default" / "releases"
    async with running(h.app) as client:
        async def delete(version: str) -> int:
            return (await client.delete(f"{releases}/{version}", headers=ORIGIN)).status_code

        assert await delete("v1") == 401
        await login(client, "admin", ADMIN_PASSWORD)
        assert (await client.put(endpoint, json=_edit_payload(), headers=ORIGIN)).status_code == 200
        assert await delete("v2") == 409
        assert await delete("v01") == 400
        assert await delete("v3") == 404
        assert (await client.delete(f"{releases}/v1")).status_code == 403
        h.app.state.launch_roles[asyncio.current_task()] = "default"
        assert await delete("v1") == 409
        h.app.state.launch_roles.clear()
        h.runtime.list_error = BackendError("unavailable")
        assert await delete("v1") == 503
        h.runtime.list_error = None
        for state in ("running", "exited"):
            shell = h.runtime.add("bob", state=state)
            h.runtime.containers["bob"] = replace(shell, skills_release="v1")
            assert await delete("v1") == 409
        h.runtime.containers.clear()
        rollback = await client.post(f"{endpoint}/rollback", json={"version": "v1"}, headers=ORIGIN)
        assert rollback.status_code == 200
        assert await delete("v1") == 409
        assert await delete("v2") == 204
        assert await delete("v2") == 404
        assert not (root / "v2").exists()
        assert (root / "v1" / "skills").is_dir()
        assert (await client.post(f"{endpoint}/rollback", json={"version": "v2"}, headers=ORIGIN)).status_code == 400
        published = await client.put(endpoint, json=_edit_payload(), headers=ORIGIN)
        assert published.json()["published"]["version"] == "v3"
        entries = (await client.get("/api/admin/audit")).json()["items"]
        assert sum(e["action"] == "admin.preset_delete_release" for e in entries) == 1


async def test_thinking_round_trip_protocol_default_and_rollback(apps: Apps) -> None:
    h = apps()
    endpoint = "/api/admin/presets/default"
    payload = _edit_payload()
    payload["models"][0]["thinking"] = False
    model = payload["models"][1]
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        for invalid in (
            {"protocol": "deepseek", "levels": ["off"]},
            {"protocol": "deepseek", "levels": ["medium"]},
            {"protocol": "openai", "levels": ["high", "high"]},
            {"protocol": "openai", "levels": ["low"], "default": "high"},
        ):
            model["thinking"] = invalid
            assert (await client.put(endpoint, json=payload, headers=ORIGIN)).status_code == 400
        for protocol, off in (("deepseek", None), ("openai", "none")):
            model["thinking"] = {"protocol": protocol, "levels": ["off", "high"], "default": "high"}
            response = await client.put(endpoint, json=payload, headers=ORIGIN)
            assert response.status_code == 200, response.text
            assert (await client.get(endpoint)).json()["models"] == payload["models"]
            preset = h.app.state.preset_injector.manager.load("default").preset
            patch = render_cordis_patch(preset, llm_base_url="http://gateway:8080/internal/llm/v1")
            rows = yaml.safe_load(patch.replace("!!js", ""))
            first, second = rows[0]["config"]["providers"][preset.llm.route]["models"]
            assert first["reasoningEfforts"] is False
            assert second["reasoningEfforts"] == {"off": off, "high": "high"}
            assert second["compat"]["thinkingFormat"] == protocol
            assert rows[1]["config"]["reasoningEffort"] == "high"
        result = await client.post(endpoint + "/rollback", json={"version": "v2"}, headers=ORIGIN)
        assert result.status_code == 200
        assert result.json()["preset"]["models"][1]["thinking"]["protocol"] == "deepseek"


async def test_preset_publish_creates_immutable_releases_updates_hash_and_rolls_back(
    apps: Apps, tmp_path: Path
) -> None:
    h = apps()
    role_root = h.app.state.preset_injector.manager.presets_dir / "default"
    orig_skill_companion = (role_root / "skills" / "companion" / "SKILL.md").read_text(encoding="utf-8")
    before_spec = h.app.state.preset_injector.render("default")

    async with running(h.app) as client:
        assert (await client.get("/api/admin/presets")).status_code == 401
        await login(client, "admin", ADMIN_PASSWORD)
        assert (await create(client, "bob", password=BOB_PASSWORD)).status_code == 201
        await client.post("/logout", headers=ORIGIN)

        await login(client, "bob", BOB_PASSWORD)
        assert (await client.get("/api/admin/presets")).status_code == 403
        await client.post("/logout", headers=ORIGIN)

        await login(client, "admin", ADMIN_PASSWORD)
        page = await client.get("/admin", headers={"accept": "text/html"})
        assert page.status_code == 200
        assert 'id="tab-presets"' in page.text
        assert 'id="view-presets"' in page.text
        for elem_id in (
            "p-api-key-env",
            "p-probe-btn",
            "model-picker-dialog",
            "p-skill-mode-preview",
            "p-plugin-details",
            "mp-select-all",
            "mp-clear",
            "mp-only-selected",
            "p-releases",
            "p-readonly-panel",
        ):
            assert f'id="{elem_id}"' in page.text
        assert 'class="readonly-bar" id="p-readonly-panel"' in page.text
        assert 'class="release-list" id="p-releases"' in page.text

        presets_js = (
            Path(__file__).resolve().parents[1] / "app" / "static" / "admin_presets.js"
        ).read_text(encoding="utf-8")
        for marker in ("effort-chip", "model-picker-item", "release-card", "release-actions"):
            assert marker in presets_js

        listing = (await client.get("/api/admin/presets")).json()["presets"]
        assert any(item["name"] == "default" and item["active_version"] is None for item in listing)

        detail = (await client.get("/api/admin/presets/default")).json()
        assert detail["llm_api_key_env"] == "OPENHARNESS_LLM_SUBKEY"
        assert detail["llm_base_url"] == "http://llm-gateway.internal:8000/v1"
        assert detail["readonly"] == {
            "image": "openharness-dsh:dsh-v0.2.2-rc.5",
            "llm_route": "lan-gateway",
            "llm_api": "openai-completions",
        }
        assert detail["releases"] == []

        # Publish v2 (system snapshots original state as v1 automatically).
        resp = await client.put("/api/admin/presets/default", json=_edit_payload(), headers=ORIGIN)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["published"]["version"] == "v2"
        assert body["preset"]["active_version"] == "v2"
        assert body["preset"]["skills_dir"] == "releases/v2/skills"
        assert body["preset"]["readonly"] == detail["readonly"]
        assert [r["version"] for r in body["preset"]["releases"]] == ["v2", "v1"]
        assert body["preset"]["releases"][0]["active"] is True
        assert body["preset"]["releases"][1]["active"] is False

        # Original skills/ and v1 snapshot remain untouched; v2 spec produces a new hash.
        assert (role_root / "skills" / "companion" / "SKILL.md").read_text(encoding="utf-8") == orig_skill_companion
        assert (role_root / "releases" / "v1" / "skills" / "companion" / "SKILL.md").is_file()
        assert (role_root / "releases" / "v2" / "cordis.patch.yml").is_file()
        v2_spec = h.app.state.preset_injector.render("default")
        assert v2_spec.preset_hash != before_spec.preset_hash

        # Stopped shell with v1 hash is flagged stale under v2 spec so wake rebuilds it.
        class _FakeImages:
            @staticmethod
            def get(_image: str) -> Any:
                return type("Img", (), {"id": "sha256:img"})()

        class _FakeNetworks:
            @staticmethod
            def get(_net: str) -> Any:
                return type("Net", (), {"id": "net-1"})()

        class _FakeDocker:
            images = _FakeImages()
            networks = _FakeNetworks()

            @staticmethod
            def close() -> None:
                return None

        backend = DockerBackend(
            h.app.state.settings, client_factory=lambda _timeout: _FakeDocker()
        )
        stopped_attrs = {
            "Image": "sha256:img",
            "Config": {
                "Image": before_spec.image,
                "Labels": {ROLE_LABEL: "default", PRESET_HASH_LABEL: before_spec.preset_hash},
            },
            "NetworkSettings": {"Networks": {h.app.state.settings.docker_network: {"NetworkID": "net-1"}}},
        }
        assert await backend._is_stale(stopped_attrs, "default", v2_spec) is True

        # Rollback to v1 restores v1 preset_hash and keeps readonly fields anchored.
        rb = await client.post(
            "/api/admin/presets/default/rollback",
            json={"version": "v1"},
            headers=ORIGIN,
        )
        assert rb.status_code == 200, rb.text
        rb_preset = rb.json()["preset"]
        assert rb_preset["active_version"] == "v1"
        assert rb_preset["skills_dir"] == "releases/v1/skills"
        assert rb_preset["readonly"] == detail["readonly"]
        restored_spec = h.app.state.preset_injector.render("default")
        assert restored_spec.preset_hash == before_spec.preset_hash
        assert await backend._is_stale(stopped_attrs, "default", restored_spec) is False

        # Audit log recorded publish + rollback without secrets.
        audit_items = (await client.get("/api/admin/audit")).json()["items"]
        actions = [entry["action"] for entry in audit_items]
        assert "admin.preset_publish" in actions
        assert "admin.preset_rollback" in actions


async def test_preset_editor_rejects_readonly_overrides_unsafe_inputs_and_pit036(
    apps: Apps,
) -> None:
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)

        # Attempting to inject image or unknown aliases is refused.
        for forbidden_key, bad_val in (
            ("base_url", "http://docker-socket-proxy:2375"),
            ("api_key_env", "BOOTSTRAP_ADMIN_PASSWORD"),
            ("image", "evil:latest"),
        ):
            payload = _edit_payload()
            payload[forbidden_key] = bad_val
            res = await client.put("/api/admin/presets/default", json=payload, headers=ORIGIN)
            assert res.status_code == 400
            assert "unknown or read-only field" in res.json()["detail"]

        # Editable upstream fields still reject control-plane URLs and non-LLM env names.
        for bad_field, bad_val in (
            ("llm_base_url", "http://docker-socket-proxy:2375"),
            ("llm_api_key_env", "BOOTSTRAP_ADMIN_PASSWORD"),
            ("plugin_registry", "not-a-url"),
        ):
            payload = _edit_payload()
            payload[bad_field] = bad_val
            res = await client.put("/api/admin/presets/default", json=payload, headers=ORIGIN)
            assert res.status_code == 400

        # PIT-036: missing YAML frontmatter or missing description is rejected.
        no_fm = _edit_payload(skills=[{"name": "coding", "content": "# No frontmatter\n"}])
        assert (await client.put("/api/admin/presets/default", json=no_fm, headers=ORIGIN)).status_code == 400

        no_desc = _edit_payload(skills=[{"name": "coding", "content": "---\nname: coding\n---\n# Hi\n"}])
        assert (await client.put("/api/admin/presets/default", json=no_desc, headers=ORIGIN)).status_code == 400

        # npx, stdio, and /home/node/.dsh remain blocked.
        npx_payload = _edit_payload(
            mcp_servers=[
                {
                    "name": "bad",
                    "transport": "streamable-http",
                    "url": "http://mcp.internal:8080/mcp",
                    "headers": {"X-Cmd": "npx -y evil"},
                }
            ]
        )
        assert (await client.put("/api/admin/presets/default", json=npx_payload, headers=ORIGIN)).status_code == 400

        home_payload = _edit_payload(description="write /home/node/.dsh/foo")
        assert (await client.put("/api/admin/presets/default", json=home_payload, headers=ORIGIN)).status_code == 400

        # Large Markdown skill (~64 KB > default 8 KB limit) is accepted; > 512 KB is refused cleanly.
        large_skill = _valid_skill("coding", "# Large\n" + ("a" * 65536) + "\n")
        ok_large = await client.put(
            "/api/admin/presets/default",
            json=_edit_payload(skills=[{"name": "coding", "content": large_skill}]),
            headers=ORIGIN,
        )
        assert ok_large.status_code == 200

        too_large_skill = _valid_skill("coding", "# Too Large\n" + ("b" * (530 * 1024)) + "\n")
        bad_large = await client.put(
            "/api/admin/presets/default",
            json=_edit_payload(skills=[{"name": "coding", "content": too_large_skill}]),
            headers=ORIGIN,
        )
        assert bad_large.status_code == 400
        assert "bbb" not in bad_large.text

        # Missing role / bad origin.
        assert (await client.get("/api/admin/presets/nonexistent")).status_code == 404
        assert (
            await client.put(
                "/api/admin/presets/default",
                json=_edit_payload(),
                headers={"origin": "https://evil.example"},
            )
        ).status_code == 403


async def test_release_files_receive_readable_permissions_before_replace(
    apps: Apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = apps()
    events: list[str] = []
    real_chmod, real_replace = os.chmod, os.replace

    def tracked_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        events.append(f"chmod {mode:o} {Path(path).name}")
        real_chmod(path, mode, *args, **kwargs)

    def tracked_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        events.append(f"replace {Path(dst).name}")
        real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", tracked_chmod)
    monkeypatch.setattr(Path, "chmod", lambda self, mode, **kw: tracked_chmod(self, mode, **kw))
    monkeypatch.setattr(os, "replace", tracked_replace)

    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        res = await client.put("/api/admin/presets/default", json=_edit_payload(), headers=ORIGIN)
        assert res.status_code == 200

    assert any(item.startswith("chmod 755 ") for item in events)
    assert any(item.startswith("chmod 644 ") for item in events)
    first_644 = next(idx for idx, item in enumerate(events) if item.startswith("chmod 644 "))
    first_replace = next(idx for idx, item in enumerate(events) if item.startswith("replace "))
    assert first_644 < first_replace


async def test_publish_carries_over_non_skill_md_files_and_drops_removed_skill(
    apps: Apps,
) -> None:
    h = apps()
    skills_root = h.app.state.preset_injector.manager.presets_dir / "default" / "skills"
    (skills_root / "companion" / "references").mkdir(parents=True)
    (skills_root / "companion" / "references" / "rules.md").write_text("keep me", encoding="utf-8")
    (skills_root / "companion" / "scripts").mkdir()
    (skills_root / "companion" / "scripts" / "run.py").write_text("print(1)\n", encoding="utf-8")
    (skills_root / "loose.md").write_text(
        '---\nname: loose\ndescription: "Top-level skill"\n---\n\nbody\n', encoding="utf-8"
    )
    (skills_root / "example" / "extra.txt").write_text("drop with example", encoding="utf-8")

    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        # Keep companion (edited), remove example, add coding.
        payload = _edit_payload(
            skills=[
                {"name": "companion", "content": _valid_skill("companion", "# Edited\n")},
                {"name": "coding", "content": _valid_skill("coding", "# New\n")},
            ]
        )
        res = await client.put("/api/admin/presets/default", json=payload, headers=ORIGIN)
        assert res.status_code == 200, res.text

        role_root = skills_root.parent
        # v1 backup keeps everything from the initial tree.
        assert (role_root / "releases" / "v1" / "skills" / "companion" / "references" / "rules.md").read_text(
            encoding="utf-8"
        ) == "keep me"
        assert (role_root / "releases" / "v1" / "skills" / "example" / "extra.txt").is_file()
        assert (role_root / "releases" / "v1" / "skills" / "loose.md").is_file()

        # v2 keeps sibling files of edited skills and top-level files, drops deleted skill's tree.
        v2_skills = role_root / "releases" / "v2" / "skills"
        assert (v2_skills / "companion" / "references" / "rules.md").read_text(encoding="utf-8") == "keep me"
        assert (v2_skills / "companion" / "scripts" / "run.py").read_text(encoding="utf-8") == "print(1)\n"
        assert (v2_skills / "loose.md").is_file()
        assert not (v2_skills / "example").exists()
        assert "# Edited" in (v2_skills / "companion" / "SKILL.md").read_text(encoding="utf-8")

        # Rollback to v1 restores example and its sibling file through the release pointer.
        rb = await client.post(
            "/api/admin/presets/default/rollback",
            json={"version": "v1", "note": "restore example"},
            headers=ORIGIN,
        )
        assert rb.status_code == 200, rb.text
        loaded = h.app.state.preset_injector.manager.load("default")
        assert (loaded.skills_dir / "example" / "extra.txt").is_file()
        assert (loaded.skills_dir / "companion" / "references" / "rules.md").is_file()

        audit_items = (await client.get("/api/admin/audit")).json()["items"]
        rb_entry = next(entry for entry in audit_items if entry["action"] == "admin.preset_rollback")
        assert rb_entry["detail"] == "version=v1 note=restore example"


@pytest.mark.parametrize(
    "bad_frontmatter",
    [
        '---\nname: my_skill\ndescription: "underscore"\n---\n\nbody\n',
        '---\nname: coding--v2\ndescription: "double dash"\n---\n\nbody\n',
        '---\nname: Coding\ndescription: "uppercase"\n---\n\nbody\n',
        '---\nname: -leading\ndescription: "leading dash"\n---\n\nbody\n',
        ' ---\nname: coding\ndescription: "leading space before delimiter"\n---\n\nbody\n',
        '---\nname: coding\ndescription: "legacy switch"\ndisableModelInvocation: true\n---\n\nbody\n',
        '---\nname: coding\ndescription: "legacy switch"\nmodelInvocable: false\n---\n\nbody\n',
        '---\nname: coding\ndescription: "legacy switch"\nuserInvocable: true\n---\n\nbody\n',
        '---\nname: coding\ndescription: "bad boolean"\nuser-invocable: maybe\n---\n\nbody\n',
    ],
)
def test_skill_validator_matches_dsh_frontmatter_rules(bad_frontmatter: str) -> None:
    with pytest.raises(PresetEditError):
        validate_skill_markdown("coding", bad_frontmatter)


def test_skill_validator_accepts_canonical_switches() -> None:
    md = (
        '---\nname: coding-v2\ndescription: "Use for code"\n'
        "disable-model-invocation: false\nuser-invocable: yes\n---\n\n# Guide\n"
    )
    assert validate_skill_markdown("coding-v2", md).endswith("\n")


@pytest.mark.parametrize("last_file", ["skills", "preset.yaml", "cordis.patch.yml"])
async def test_incomplete_release_directory_is_moved_aside_not_reused(apps: Apps, last_file: str) -> None:
    h = apps()
    role_root = h.app.state.preset_injector.manager.presets_dir / "default"
    leftover = role_root / "releases" / "v2" / "skills" / "ghost"
    leftover.mkdir(parents=True)
    (leftover / "SKILL.md").write_text(_valid_skill("ghost"), encoding="utf-8")
    partial = leftover.parents[1]
    if last_file != "skills":
        (partial / "preset.yaml").write_bytes((role_root / "preset.yaml").read_bytes())
    if last_file == "cordis.patch.yml":
        (partial / last_file).write_text("[]", encoding="utf-8")
    store = h.app.state.preset_store
    assert not store.get_detail("default").releases
    with pytest.raises(PresetEditError, match="不存在"):
        store.rollback("default", version="v2")

    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        res = await client.put("/api/admin/presets/default", json=_edit_payload(), headers=ORIGIN)
        assert res.status_code == 200, res.text
        assert res.json()["published"]["version"] == "v2"

    v2_skills = role_root / "releases" / "v2" / "skills"
    assert (v2_skills / "coding" / "SKILL.md").is_file()
    assert not (v2_skills / "ghost").exists()
    quarantined = list((role_root / "releases").glob(".incomplete-v2-*"))
    assert len(quarantined) == 1
    assert (quarantined[0] / "skills" / "ghost" / "SKILL.md").is_file()


async def test_damaged_active_release_is_never_moved_aside(apps: Apps) -> None:
    h = apps()
    role_root = h.app.state.preset_injector.manager.presets_dir / "default"
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        url = "/api/admin/presets/default"
        assert (await client.put(url, json=_edit_payload(), headers=ORIGIN)).status_code == 200
        active = role_root / "releases" / "v2"
        (active / "meta.json").rename(active / "meta.bak")
        before = (role_root / "preset.yaml").read_bytes()
        response = await client.put(url, json=_edit_payload(), headers=ORIGIN)
        assert response.status_code == 400
        assert (active / "meta.bak").is_file()
        assert (role_root / "preset.yaml").read_bytes() == before


async def test_broken_role_stays_visible_in_preset_list(apps: Apps) -> None:
    h = apps()
    # ``two_role_presets`` already seeds a ``broken`` directory beside ``default`` and ``viewer``.
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        listing = (await client.get("/api/admin/presets")).json()["presets"]
        by_name = {item["name"]: item for item in listing}
        assert "default" in by_name and "error" not in by_name["default"]
        assert "broken" in by_name and by_name["broken"]["error"]
        # Detail does not expose a companion-free preset_hash that disagrees with /admin#containers.
        detail = (await client.get("/api/admin/presets/default")).json()
        assert "preset_hash" not in detail


def test_write_atomic_retries_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "preset.yaml"
    target.write_text("old\n", encoding="utf-8")
    real_replace = os.replace
    calls = 0

    def flaky_replace(src: Any, dst: Any) -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise PermissionError(13, "sharing violation")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    write_atomic(target, "new\n")
    assert calls == 3
    assert target.read_text(encoding="utf-8") == "new\n"


def test_write_atomic_survives_concurrent_readers(tmp_path: Path) -> None:
    target = tmp_path / "preset.yaml"
    target.write_text("v0\n", encoding="utf-8")
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            try:
                target.read_text(encoding="utf-8")
            except OSError:
                pass
            time.sleep(0.001)

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for thread in threads:
        thread.start()
    try:
        for idx in range(1, 40):
            write_atomic(target, f"v{idx}\n")
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    assert target.read_text(encoding="utf-8") == "v39\n"


def test_preset_store_refuses_symlinks_in_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = tmp_path / "presets" / "demo"
    (role / "skills" / "coding").mkdir(parents=True)
    (role / "skills" / "coding" / "SKILL.md").write_text(_valid_skill("coding"), encoding="utf-8")
    suspect = role / "skills" / "coding" / "link.txt"
    suspect.write_text("placeholder", encoding="utf-8")
    (role / "preset.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "demo",
                "display_name": "Demo",
                "image": "openharness-dsh:test",
                "skills_dir": "skills",
                "llm": {
                    "route": "lan",
                    "display_name": "LAN",
                    "api": "openai-completions",
                    "base_url": "http://llm-gateway.internal:8000/v1",
                    "api_key_env": "OPENHARNESS_LLM_SUBKEY",
                    "models": [{"id": "m1", "name": "M1", "context_window": 1000, "max_tokens": 200}],
                },
                "default_provider": "lan",
                "default_model": "m1",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    # Windows does not grant symlink creation without Developer Mode; mark this path as a link.
    real_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path, "is_symlink", lambda self: True if self == suspect else real_is_symlink(self)
    )
    store = PresetStore(PresetManager(tmp_path / "presets"))
    with pytest.raises(PresetEditError, match="符号链接"):
        store.publish(
            "demo",
            display_name="Demo",
            description="",
            llm_display_name="LAN",
            default_model="m1",
            models=[{"id": "m1", "name": "M1", "context_window": 1000, "max_tokens": 200}],
            mcp_servers=[],
            skills=[{"name": "coding", "content": _valid_skill("coding")}],
            actor="admin",
        )


async def test_invalidated_inflight_read_cannot_repopulate_cache(apps: Apps, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENHARNESS_LLM_SUBKEY", "fake-key")
    h = apps()
    async with running(h.app):
        proxy = h.app.state.llm_proxy
        manager = proxy._preset_manager
        load = manager.load
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        resume = threading.Event()

        def paused_load(role: str):
            loaded = load(role)
            loop.call_soon_threadsafe(started.set)
            assert resume.wait(5)
            return loaded

        monkeypatch.setattr(manager, "load", paused_load)
        pending = asyncio.create_task(proxy._resolve_upstream("default"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            proxy.invalidate_preset_cache("default")
        finally:
            resume.set()
        await pending
        assert "default" not in proxy._preset_cache


async def test_editable_upstream_plugin_fields_clear_cache_and_restore_on_rollback(
    apps: Apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENHARNESS_LLM_SUBKEY", "sk-default-subkey-000")
    monkeypatch.setenv("OPENHARNESS_LLM_TEAM_B", "sk-team-b-secret-999")
    monkeypatch.setenv("LLM_API_KEY_ALT", "sk-alt-secret-111")
    h = apps()
    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        detail = (await client.get("/api/admin/presets/default")).json()
        env_map = {item["name"]: item["configured"] for item in detail["available_api_key_envs"]}
        assert env_map["OPENHARNESS_LLM_TEAM_B"] is True
        assert env_map["LLM_API_KEY_ALT"] is True
        assert "BOOTSTRAP_ADMIN_PASSWORD" not in env_map
        assert "GATEWAY_SECRET" not in env_map
        assert "sk-team-b-secret-999" not in str(detail)

        # Warm the 5-second upstream cache before editing.
        proxy: LlmProxyService = h.app.state.llm_proxy
        await proxy._resolve_upstream("default")
        assert "default" in proxy._preset_cache

        payload = _edit_payload()
        payload["llm_base_url"] = "https://api.example.internal/v1"
        payload["llm_api_key_env"] = "OPENHARNESS_LLM_TEAM_B"
        payload["plugin_registry"] = "http://verdaccio:4873/"
        payload["plugin_index_url"] = "http://verdaccio:4873/index.json"
        pub = await client.put("/api/admin/presets/default", json=payload, headers=ORIGIN)
        assert pub.status_code == 200, pub.text
        assert "default" not in proxy._preset_cache

        v2 = pub.json()["preset"]
        assert v2["llm_base_url"] == "https://api.example.internal/v1"
        assert v2["llm_api_key_env"] == "OPENHARNESS_LLM_TEAM_B"
        assert v2["plugin_registry"] == "http://verdaccio:4873/"
        assert v2["plugin_index_url"] == "http://verdaccio:4873/index.json"
        patch = render_cordis_patch(
            h.app.state.preset_injector.manager.load("default").preset,
            llm_base_url="http://gateway:8080/internal/llm/v1",
        )
        assert "plugin-manager" in patch and "plugin-market" in patch

        # Warm cache again, then roll back to v1 and confirm all 4 fields revert & cache clears.
        await proxy._resolve_upstream("default")
        assert "default" in proxy._preset_cache
        rb = await client.post(
            "/api/admin/presets/default/rollback",
            json={"version": "v1"},
            headers=ORIGIN,
        )
        assert rb.status_code == 200, rb.text
        assert "default" not in proxy._preset_cache
        restored = rb.json()["preset"]
        assert restored["llm_base_url"] == "http://llm-gateway.internal:8000/v1"
        assert restored["llm_api_key_env"] == "OPENHARNESS_LLM_SUBKEY"
        assert restored["plugin_registry"] is None
        assert restored["plugin_index_url"] is None


async def test_probe_upstream_models_handles_success_auth_404_unset_and_guards(
    tmp_path: Path, database: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENHARNESS_LLM_SUBKEY", "sk-real-secret-do-not-leak")
    monkeypatch.delenv("OPENHARNESS_LLM_UNSET_PROBE", raising=False)
    presets = two_role_presets(tmp_path)
    cfg = reaper_settings(
        tmp_path,
        presets_dir=presets,
        bootstrap_admin_id_number=id_number_for("admin"),
        bootstrap_admin_password=ADMIN_PASSWORD,
    )

    def _mock_upstream(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        if request.url.host == "ok-upstream.internal":
            assert request.headers["authorization"] == "Bearer sk-real-secret-do-not-leak"
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": "z-model", "context_length": 131072, "max_output_tokens": 16384},
                        {"id": "a-model", "name": "Alpha Model"},
                    ],
                },
            )
        if request.url.host == "unauth.internal":
            return httpx.Response(401, json={"error": "bad key"})
        if request.url.host == "no-models.internal":
            return httpx.Response(404, json={"error": "not found"})
        if request.url.host == "oversized-header.internal":
            return httpx.Response(
                200,
                headers={"content-length": str(3 * 1024 * 1024)},
                content=b"{}",
            )
        if request.url.host == "oversized-stream.internal":
            class _HugeStream(httpx.AsyncByteStream):
                async def __aiter__(self) -> Any:
                    chunk = b"x" * (512 * 1024)
                    for _ in range(6):
                        yield chunk

            return httpx.Response(200, stream=_HugeStream())
        raise httpx.ConnectError("refused", request=request)

    llm_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_upstream))
    app = create_app(
        cfg,
        database=database,
        runtime=FakeRuntime(Clock()),
        llm_http_client=llm_client,
    )
    try:
        async with running(app) as client:
            await login(client, "admin", ADMIN_PASSWORD)

            ok = await client.post(
                "/api/admin/presets/default/probe-models",
                json={"base_url": "https://ok-upstream.internal/v1", "api_key_env": "OPENHARNESS_LLM_SUBKEY"},
                headers=ORIGIN,
            )
            assert ok.status_code == 200
            body = ok.json()
            assert body["ok"] is True
            assert body["status_code"] == 200
            assert body["models"] == [
                {"id": "a-model", "name": "Alpha Model", "context_window": None, "max_tokens": None},
                {"id": "z-model", "name": "z-model", "context_window": 131072, "max_tokens": 16384},
            ]

            unauth = await client.post(
                "/api/admin/presets/default/probe-models",
                json={"base_url": "https://unauth.internal/v1", "api_key_env": "OPENHARNESS_LLM_SUBKEY"},
                headers=ORIGIN,
            )
            assert unauth.status_code == 200
            assert unauth.json()["ok"] is False
            assert unauth.json()["status_code"] == 401
            assert "sk-real-secret-do-not-leak" not in unauth.text

            no_models = await client.post(
                "/api/admin/presets/default/probe-models",
                json={"base_url": "https://no-models.internal/v1", "api_key_env": "OPENHARNESS_LLM_SUBKEY"},
                headers=ORIGIN,
            )
            assert no_models.status_code == 200
            assert no_models.json()["ok"] is False
            assert no_models.json()["status_code"] == 404

            unset = await client.post(
                "/api/admin/presets/default/probe-models",
                json={"base_url": "https://ok-upstream.internal/v1", "api_key_env": "OPENHARNESS_LLM_UNSET_PROBE"},
                headers=ORIGIN,
            )
            assert unset.status_code == 200
            assert unset.json()["ok"] is False
            assert "未设置" in unset.json()["error"]

            bad_url = await client.post(
                "/api/admin/presets/default/probe-models",
                json={"base_url": "http://docker-socket-proxy:2375", "api_key_env": "OPENHARNESS_LLM_SUBKEY"},
                headers=ORIGIN,
            )
            assert bad_url.status_code == 400

            bad_env = await client.post(
                "/api/admin/presets/default/probe-models",
                json={"base_url": "https://ok-upstream.internal/v1", "api_key_env": "BOOTSTRAP_ADMIN_PASSWORD"},
                headers=ORIGIN,
            )
            assert bad_env.status_code == 400

            for huge_host in ("oversized-header.internal", "oversized-stream.internal"):
                huge = await client.post(
                    "/api/admin/presets/default/probe-models",
                    json={"base_url": f"https://{huge_host}/v1", "api_key_env": "OPENHARNESS_LLM_SUBKEY"},
                    headers=ORIGIN,
                )
                assert huge.status_code == 200
                assert huge.json()["ok"] is False
                assert "2 MiB" in huge.json()["error"]
    finally:
        await llm_client.aclose()


async def test_corrupted_release_floor_does_not_block_publish_or_delete(apps: Apps) -> None:
    h = apps()
    endpoint = "/api/admin/presets/default"
    root = h.app.state.preset_injector.manager.presets_dir / "default" / "releases"
    floor = root / ".last-deleted"

    async with running(h.app) as client:
        await login(client, "admin", ADMIN_PASSWORD)
        assert (await client.put(endpoint, json=_edit_payload(), headers=ORIGIN)).status_code == 200
        assert (await client.put(endpoint, json=_edit_payload(), headers=ORIGIN)).status_code == 200

        floor.write_text("", encoding="ascii")
        assert (await client.delete(f"{endpoint}/releases/v2", headers=ORIGIN)).status_code == 204
        assert floor.read_text(encoding="ascii").strip() == "2"

        floor.write_text("not-a-number\n", encoding="ascii")
        pub = await client.put(endpoint, json=_edit_payload(), headers=ORIGIN)
        assert pub.status_code == 200
        assert pub.json()["published"]["version"] == "v4"
