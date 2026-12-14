"""Layer-3 acceptance: cordis.patch.yml shape, no npx, personal volume untouched."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from app.llm_proxy import LLM_TOKEN_ENV
from app.presets.injector import PresetInjector, render_cordis_patch
from app.presets.manager import PresetLoadError, PresetManager
from app.presets.schemas import (
    PATCH_MOUNT,
    PERSONAL_VOLUME,
    SKILL_ENV,
    SKILLS_MOUNT,
    MountSpec,
    RolePreset,
)
from app.presets.template_runner import TemplateRunner

GATEWAY_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = GATEWAY_DIR.parent
PROXY_URL = "http://gateway:8080/internal/llm/v1"


class _Loader(yaml.SafeLoader):
    """Accept the ``!!js`` tag emitted for the plugin-market disabled flag."""


def _construct_js(loader: yaml.SafeLoader, node: yaml.Node) -> str:
    return loader.construct_scalar(node)  # type: ignore[arg-type]


_Loader.add_constructor("tag:yaml.org,2002:js", _construct_js)


def _preset_dict(name: str, *, role_header: str, model: str = "deepseek-v3") -> dict:
    return {
        "name": name,
        "display_name": name,
        "description": "",
        "image": "openharness-dsh:dsh-v0.2.2-rc.5",
        "skills_dir": "skills",
        "llm": {
            "route": "lan-gateway",
            "display_name": "LAN Model Gateway",
            "api": "openai-completions",
            "base_url": "http://llm-gateway.internal:8000/v1",
            "api_key_env": "OPENHARNESS_LLM_SUBKEY",
            "models": [
                {
                    "id": model,
                    "name": model,
                    "context_window": 65536,
                    "max_tokens": 8192,
                }
            ],
        },
        "default_provider": "lan-gateway",
        "default_model": model,
        "mcp_servers": [
            {
                "name": "lan-kb",
                "transport": "streamable-http",
                "url": "http://mcp-kb.internal:8080/mcp",
                "headers": {"X-OpenHarness-Role": role_header},
            }
        ],
        "plugin_registry": "http://verdaccio:4873/",
        "plugin_index_url": "http://verdaccio:4873/index.json",
    }


def _write_preset(root: Path, name: str, **overrides: object) -> None:
    preset_dir = root / name
    (preset_dir / "skills").mkdir(parents=True, exist_ok=True)
    (preset_dir / "skills" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    document = _preset_dict(name, role_header=name)
    document.update(overrides)
    (preset_dir / "preset.yaml").write_text(
        yaml.safe_dump(document, sort_keys=False),
        encoding="utf-8",
    )


def _parse(patch: str) -> list:
    return yaml.load(patch, Loader=_Loader)


def test_shipped_default_preset_matches_the_locked_patch() -> None:
    manager = PresetManager(REPO_ROOT / "data" / "presets")
    loaded = manager.load("default")
    patch = render_cordis_patch(loaded.preset, llm_base_url=PROXY_URL)
    docs = _parse(patch)
    by_id = {item["id"]: item for item in docs if "id" in item}

    providers = by_id["llm-pi-ai"]["config"]["providers"]
    assert isinstance(providers, dict)
    assert providers["lan-gateway"]["api"] == "openai-completions"
    # The container calls the gateway's proxy with the virtual-token variable; the
    # preset's own upstream and real-key variable are the gateway's business only.
    assert providers["lan-gateway"]["baseURL"] == PROXY_URL
    assert providers["lan-gateway"]["apiKeyEnv"] == LLM_TOKEN_ENV
    assert "sk-" not in patch
    assert "llm-gateway.internal" not in patch
    assert "OPENHARNESS_LLM_SUBKEY" not in patch

    assert by_id["agent-default-model"]["config"] == {
        "provider": "lan-gateway",
        "model": "deepseek-v3",
    }
    assert "mcp-manager" not in by_id
    assert "plugin-manager" not in by_id
    assert by_id["sandbox-policy"]["config"]["mode"] == "workspace-write"
    assert by_id["approval"]["config"]["policy"] == "ask"
    permission = by_id["permission"]["config"]
    # DSH's own presets only. A confining default is what makes ``ask`` able to prompt.
    assert permission["defaultPreset"] == "workspace-write"
    assert permission["presets"] == {
        "read-only": {"sandbox": "read-only", "approval": "ask", "name": "read-only"},
        "workspace-write": {
            "sandbox": "workspace-write",
            "approval": "ask",
            "name": "workspace-write",
        },
        "danger-full-access": {
            "sandbox": "danger-full-access",
            "approval": "never",
            "name": "danger-full-access",
        },
    }
    assert "container-guarded" not in patch

    insert = next(item["insert"] for item in docs if "insert" in item)
    assert [entry["id"] for entry in insert] == ["mcp-platform-lan-kb"]
    mcp_entry = insert[0]
    assert mcp_entry["name"] == "@deepseek-ai/dsh-mcp-client"
    assert mcp_entry["config"]["serverName"] == "platform-lan-kb"
    assert mcp_entry["config"]["transport"] == "streamable-http"
    assert mcp_entry["config"]["startupTimeoutMs"] == 4000
    assert mcp_entry["config"]["headers"]["X-OpenHarness-Role"] == "default"
    assert PERSONAL_VOLUME not in patch
    assert not re.search(r"\bnpx\b", patch, re.I)
    assert "\r" not in patch


def test_optional_plugin_fields_render_when_configured(tmp_path: Path) -> None:
    presets = tmp_path / "presets"
    _write_preset(presets, "default")
    loaded = PresetManager(presets).load("default")
    patch = render_cordis_patch(loaded.preset, llm_base_url=PROXY_URL)
    docs = _parse(patch)
    by_id = {item["id"]: item for item in docs if "id" in item}
    assert by_id["plugin-manager"]["config"]["registry"] == "http://verdaccio:4873/"
    assert by_id["plugin-manager"]["config"]["fallbackRegistries"] == []
    insert = next(item["insert"] for item in docs if "insert" in item)
    assert [entry["id"] for entry in insert] == [
        "mcp-platform-lan-kb",
        "plugin-market",
        "ui-plugin-market",
    ]
    assert insert[1]["name"] == "@deepseek-ai/dsh-plugin-market"
    assert insert[1]["disabled"] == "!ctx.get('profileContext')"
    assert "!!js" in patch


def test_two_roles_render_different_patches_and_only_read_only_mounts(tmp_path: Path) -> None:
    presets = tmp_path / "presets"
    _write_preset(presets, "default", **{"description": "one"})
    _write_preset(presets, "dev")
    # Rewrite the dev header by replacing the dumped file's role value.
    dev_yaml = (presets / "dev" / "preset.yaml").read_text(encoding="utf-8")
    dev_yaml = dev_yaml.replace("X-OpenHarness-Role: dev", "X-OpenHarness-Role: developer")
    (presets / "dev" / "preset.yaml").write_text(dev_yaml, encoding="utf-8")

    injector = PresetInjector(PresetManager(presets), tmp_path / "generated")
    default = injector.render("default")
    dev = injector.render("dev")
    assert default.patch_yaml != dev.patch_yaml
    assert "X-OpenHarness-Role: developer" in dev.patch_yaml
    for spec in (default, dev):
        assert spec.env == {SKILL_ENV: SKILLS_MOUNT}
        assert {mount.target for mount in spec.mounts} == {SKILLS_MOUNT, PATCH_MOUNT}
        assert all(mount.read_only for mount in spec.mounts)
        assert PERSONAL_VOLUME not in spec.patch_yaml
        assert spec.llm_api_key_env == "OPENHARNESS_LLM_SUBKEY"
        assert spec.llm_proxy_token_env == LLM_TOKEN_ENV
        assert f"baseURL: {PROXY_URL}" in spec.patch_yaml
        assert Path(spec.patch_path).is_absolute()
        written = Path(spec.patch_path).read_text(encoding="utf-8")
        assert written == spec.patch_yaml
        assert "\r" not in written


# PIT-030: ``mkstemp`` answers 0600 and a containerised gateway hands that mode to
# ``node`` as it is, so the shell exits at boot with EACCES. The call order is
# asserted on every platform; Windows mounts carry no mode bits to inspect.
def test_rendered_patch_is_readable_by_dshs_own_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_preset(tmp_path / "presets", "default")
    events: list[str] = []
    real_chmod, real_replace = os.chmod, os.replace

    def chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        target = Path(path)
        # The file is still under its temp name here, hence "file" rather than a name.
        events.append(f"chmod {mode:o} {target.name if target.is_dir() else 'file'}")
        real_chmod(path, mode, *args, **kwargs)

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        events.append("replace")
        real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(Path, "chmod", lambda self, mode, **options: chmod(self, mode, **options))
    monkeypatch.setattr(os, "replace", replace)
    spec = PresetInjector(PresetManager(tmp_path / "presets"), tmp_path / "generated").render("default")

    patch_file = Path(spec.patch_path)
    assert events.index("chmod 644 file") < events.index("replace")
    for directory in (patch_file.parent, patch_file.parent.parent):
        assert f"chmod 755 {directory.name}" in events
    if os.name == "posix":
        assert stat.S_IMODE(patch_file.stat().st_mode) == 0o644
        for directory in (patch_file.parent, patch_file.parent.parent):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o755


def test_stdio_and_npx_and_personal_volume_are_rejected(tmp_path: Path) -> None:
    stdio = _preset_dict("default", role_header="default")
    stdio["mcp_servers"][0]["transport"] = "stdio"
    with pytest.raises(ValidationError, match="streamable-http"):
        RolePreset.model_validate(stdio)

    npx = _preset_dict("default", role_header="default")
    npx["mcp_servers"][0]["headers"] = {"X-Command": "npx -y evil"}
    with pytest.raises(ValidationError, match="npx"):
        RolePreset.model_validate(npx)

    home = _preset_dict("default", role_header="default")
    home["description"] = "write /home/node/.dsh"
    with pytest.raises(ValidationError, match="personal volume|/home/node/.dsh"):
        RolePreset.model_validate(home)

    with pytest.raises(ValidationError, match="read-only"):
        MountSpec(source="/tmp/skills", target=SKILLS_MOUNT, read_only=False)
    with pytest.raises(ValidationError, match="personal volume|/home/node/.dsh"):
        MountSpec(source="/tmp/home", target=PERSONAL_VOLUME, read_only=True)
    with pytest.raises(ValidationError, match="personal volume|/home/node/.dsh"):
        MountSpec(source="/tmp/home", target="/home/node/.dsh/skills", read_only=True)
    with pytest.raises(ValidationError, match="personal volume|/home/node/.dsh"):
        MountSpec(source="/tmp/home", target="/home/node/x/../.dsh", read_only=True)


def test_render_resolves_a_relative_output_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    presets = tmp_path / "presets"
    _write_preset(presets, "default")
    monkeypatch.chdir(tmp_path)
    spec = PresetInjector(PresetManager(presets), Path("generated")).render("default")
    patch_path = Path(spec.patch_path)
    assert patch_path.is_absolute()
    assert patch_path == (tmp_path / "generated" / "default" / "cordis.patch.yml").resolve()
    assert patch_path.read_text(encoding="utf-8") == spec.patch_yaml
    assert list(patch_path.parent.glob(".cordis-*.tmp")) == []


def test_duplicate_model_and_mcp_names_are_rejected() -> None:
    duplicated_model = _preset_dict("default", role_header="default")
    duplicated_model["llm"]["models"].append(dict(duplicated_model["llm"]["models"][0]))
    with pytest.raises(ValidationError, match="model ids must be unique"):
        RolePreset.model_validate(duplicated_model)

    duplicated_mcp = _preset_dict("default", role_header="default")
    duplicated_mcp["mcp_servers"].append(dict(duplicated_mcp["mcp_servers"][0]))
    with pytest.raises(ValidationError, match="mcp server names must be unique"):
        RolePreset.model_validate(duplicated_mcp)


def test_manager_rejects_path_escape_and_missing_skills(tmp_path: Path) -> None:
    presets = tmp_path / "presets"
    _write_preset(presets, "default")
    manager = PresetManager(presets)
    assert manager.list_roles() == ["default"]
    with pytest.raises(PresetLoadError):
        manager.load("../default")
    with pytest.raises(PresetLoadError):
        manager.load("missing")

    escaped = _preset_dict("default", role_header="default")
    escaped["skills_dir"] = "../secrets"
    (presets / "default" / "preset.yaml").write_text(
        yaml.safe_dump(escaped, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises((ValidationError, PresetLoadError)):
        manager.load("default")


def test_presets_package_never_imports_docker() -> None:
    app_dir = GATEWAY_DIR / "app" / "presets"
    offenders = [
        path.name
        for path in app_dir.rglob("*.py")
        if re.search(r"^\s*(?:import docker\b|from docker\b)", path.read_text(encoding="utf-8"), re.M)
    ]
    assert offenders == []


async def test_template_runner_is_a_phase2_stub() -> None:
    with pytest.raises(NotImplementedError):
        await TemplateRunner().launch("default")
