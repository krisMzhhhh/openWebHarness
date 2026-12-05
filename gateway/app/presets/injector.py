"""Compile a role preset into the measured ``cordis.patch.yml`` and a launch spec.

The patch replaces each plugin ``config`` wholesale (see PIT-002). Skills are
not written into the patch: they are a read-only mount plus
``DSH_BUNDLED_SKILL_DIR``. Nothing here mounts or writes ``/home/node/.dsh``.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import yaml

from app.presets.manager import PresetManager
from app.presets.schemas import (
    PATCH_MOUNT,
    SKILL_ENV,
    SKILLS_MOUNT,
    ContainerLaunchSpec,
    MountSpec,
    RolePreset,
)

# Timeouts locked by the 2026-12-04 contract run. Not author-configurable.
_PLUGIN_TIMEOUT_MS = 2000
_MARKET_FETCH_TIMEOUT_MS = 3000
_MARKET_GIT_TIMEOUT_MS = 3000


class JsExpr(str):
    """Scalar dumped as a YAML ``!!js`` tag (plugin-market ``disabled``)."""


class _Dumper(yaml.SafeDumper):
    """Dumper that knows ``!!js`` and does not reorder mapping keys."""


def _represent_js(dumper: yaml.SafeDumper, data: JsExpr) -> yaml.Node:
    return dumper.represent_scalar("tag:yaml.org,2002:js", str(data), style='"')


_Dumper.add_representer(JsExpr, _represent_js)


def render_cordis_patch(preset: RolePreset) -> str:
    """Render the six locked patch sections for ``preset``.

    ``providers`` is a dict keyed by route name. Permission presets are the
    full table plus ``container-guarded``, because a partial ``config`` would
    replace the upstream table. The plugin market is an ``insert``, since the
    default ``web`` profile does not load it.
    """
    document: list[object] = [
        {
            "id": "llm-pi-ai",
            "config": {
                "providers": {
                    preset.llm.route: {
                        "displayName": preset.llm.display_name,
                        "api": preset.llm.api,
                        "baseURL": preset.llm.base_url,
                        "apiKeyEnv": preset.llm.api_key_env,
                        "models": [
                            {
                                "id": model.id,
                                "name": model.name,
                                "contextWindow": model.context_window,
                                "maxTokens": model.max_tokens,
                            }
                            for model in preset.llm.models
                        ],
                    }
                }
            },
        },
        {
            "id": "agent-default-model",
            "config": {"provider": preset.default_provider, "model": preset.default_model},
        },
        {
            "id": "mcp-manager",
            "config": {
                "servers": {
                    server.name: {
                        "transport": server.transport,
                        "url": server.url,
                        **({"headers": server.headers} if server.headers else {}),
                    }
                    for server in preset.mcp_servers
                }
            },
        },
        {
            "id": "plugin-manager",
            "config": {
                "registry": preset.plugin_registry,
                "fallbackRegistries": [],
                "githubConnectionTimeoutMs": _PLUGIN_TIMEOUT_MS,
                "gitTransportTimeoutMs": _PLUGIN_TIMEOUT_MS,
                "detailFetchTimeoutMs": _PLUGIN_TIMEOUT_MS,
            },
        },
        {"id": "sandbox-policy", "config": {"mode": "danger-full-access"}},
        {"id": "approval", "config": {"policy": "ask"}},
        {
            "id": "permission",
            "config": {
                "presets": {
                    "read-only": {
                        "sandbox": "read-only",
                        "approval": "ask",
                        "name": "read-only",
                    },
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
                    "container-guarded": {
                        "sandbox": "danger-full-access",
                        "approval": "ask",
                        "name": "container-guarded",
                        "description": "Container boundary with interactive command approval.",
                    },
                },
                "defaultPreset": "container-guarded",
            },
        },
        {
            "insert": [
                {
                    "id": "plugin-market",
                    "name": "@deepseek-ai/dsh-plugin-market",
                    "disabled": JsExpr("!ctx.get('profileContext')"),
                    "config": {
                        "indexes": [preset.plugin_index_url],
                        "fetchTimeoutMs": _MARKET_FETCH_TIMEOUT_MS,
                        "detailGitTimeoutMs": _MARKET_GIT_TIMEOUT_MS,
                    },
                },
                {
                    "id": "ui-plugin-market",
                    "name": "@deepseek-ai/dsh-client-ui-plugin-market",
                },
            ]
        },
    ]
    text = yaml.dump(
        document,
        Dumper=_Dumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=4096,
    )
    if not text.endswith("\n"):
        text += "\n"
    return text.replace("\r\n", "\n").replace("\r", "\n")


class PresetInjector:
    """Pure compiler: role name in, ``ContainerLaunchSpec`` out."""

    def __init__(self, manager: PresetManager, output_dir: Path) -> None:
        self.manager = manager
        # Layer 4 bind-mounts this path; a relative path would be resolved
        # against the Docker daemon's cwd and fail.
        self.output_dir = output_dir.resolve()

    def render(self, role: str) -> ContainerLaunchSpec:
        loaded = self.manager.load(role)
        patch = render_cordis_patch(loaded.preset)
        destination = self.output_dir / loaded.preset.name
        destination.mkdir(parents=True, exist_ok=True)
        patch_path = destination / "cordis.patch.yml"
        _write_atomic(patch_path, patch)
        return ContainerLaunchSpec(
            image=loaded.preset.image,
            env={SKILL_ENV: SKILLS_MOUNT},
            mounts=[
                MountSpec(source=str(loaded.skills_dir), target=SKILLS_MOUNT, read_only=True),
                MountSpec(source=str(patch_path), target=PATCH_MOUNT, read_only=True),
            ],
            patch_yaml=patch,
            patch_path=str(patch_path.resolve()),
            llm_api_key_env=loaded.preset.llm.api_key_env,
        )


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` via a same-directory temp file so readers never see a partial patch."""
    temporary: Path | None = None
    try:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".cordis-", suffix=".tmp")
        temporary = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
