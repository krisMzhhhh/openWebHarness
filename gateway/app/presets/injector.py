"""Compile a role preset into the measured ``cordis.patch.yml`` and a launch spec.

The patch replaces each plugin ``config`` wholesale (see PIT-002 / PIT-008),
while platform and companion MCP servers are emitted as ``insert`` static
``@deepseek-ai/dsh-mcp-client`` rows so ``mcp-manager`` stays free for the
employee's personal volume (PIT-028 / ADR-004). Skills are a read-only mount
plus ``DSH_BUNDLED_SKILL_DIR``. Nothing here mounts or writes ``/home/node/.dsh``.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path

import yaml

from app.presets.manager import PresetManager
from app.presets.schemas import (
    _ENV_NAME,
    COMPANION_MCP_PREFIX,
    DEFAULT_MCP_STARTUP_TIMEOUT_MS,
    MCP_CLIENT_PLUGIN,
    PATCH_MOUNT,
    PLATFORM_MCP_PREFIX,
    SKILL_ENV,
    SKILLS_MOUNT,
    CompanionMcpSpec,
    ContainerLaunchSpec,
    MountSpec,
    RolePreset,
    _require_http_url,
    prefixed_mcp_name,
)

# Timeouts locked by the 2026-12-04 contract run. Not author-configurable.
_PLUGIN_TIMEOUT_MS = 2000
_MARKET_FETCH_TIMEOUT_MS = 3000
_MARKET_GIT_TIMEOUT_MS = 3000
_USER_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,57}[a-z0-9])?$")


class JsExpr(str):
    """Scalar dumped as a YAML ``!!js`` tag (plugin-market ``disabled``)."""


class _Dumper(yaml.SafeDumper):
    """Dumper that knows ``!!js`` and does not reorder mapping keys."""


def _represent_js(dumper: yaml.SafeDumper, data: JsExpr) -> yaml.Node:
    return dumper.represent_scalar("tag:yaml.org,2002:js", str(data), style='"')


_Dumper.add_representer(JsExpr, _represent_js)


def _build_static_mcp_rows(
    preset: RolePreset,
    companion_mcps: Sequence[CompanionMcpSpec],
    mcp_startup_timeout_ms: int,
) -> list[dict[str, object]]:
    if mcp_startup_timeout_ms <= 0:
        raise ValueError("mcp_startup_timeout_ms must be > 0")
    rows: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()

    def _append_row(row_id: str, server_name: str, config: dict[str, object]) -> None:
        if row_id in seen_ids or server_name in seen_names:
            raise ValueError(f"duplicate static MCP row: {row_id} / {server_name}")
        seen_ids.add(row_id)
        seen_names.add(server_name)
        rows.append({"id": row_id, "name": MCP_CLIENT_PLUGIN, "config": config})

    for server in preset.mcp_servers:
        server_name = prefixed_mcp_name(PLATFORM_MCP_PREFIX, server.name)
        config: dict[str, object] = {
            "serverName": server_name,
            "transport": server.transport,
            "url": server.url,
            "startupTimeoutMs": mcp_startup_timeout_ms,
        }
        if server.headers:
            config["headers"] = dict(server.headers)
        _append_row(f"mcp-{server_name}", server_name, config)

    for comp in companion_mcps:
        server_name = prefixed_mcp_name(COMPANION_MCP_PREFIX, comp.slot)
        headers: dict[str, object] = {
            "Authorization": JsExpr(f"'Bearer ' + process.env.{comp.token_env}"),
            **comp.headers,
        }
        config = {
            "serverName": server_name,
            "transport": "streamable-http",
            "url": comp.url,
            "headers": headers,
            "startupTimeoutMs": comp.startup_timeout_ms,
        }
        _append_row(f"mcp-{server_name}", server_name, config)

    return rows


def compute_preset_hash(patch_yaml: str, skills_dir: Path) -> str:
    """Deterministic SHA-256 over the rendered patch and the read-only skills tree."""
    digest = hashlib.sha256()
    digest.update(b"patch\0")
    digest.update(patch_yaml.encode("utf-8"))
    root = skills_dir.resolve()
    files = sorted(
        (path for path in root.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    for file_path in files:
        rel = file_path.relative_to(root).as_posix().encode("utf-8")
        data = file_path.read_bytes()
        digest.update(b"\0file\0")
        digest.update(rel)
        digest.update(f"\0{len(data)}\0".encode("ascii"))
        digest.update(data)
    return digest.hexdigest()


def render_cordis_patch(
    preset: RolePreset,
    *,
    companion_mcps: Sequence[CompanionMcpSpec] = (),
    mcp_startup_timeout_ms: int = DEFAULT_MCP_STARTUP_TIMEOUT_MS,
    llm_base_url_override: str | None = None,
    llm_api_key_env_override: str | None = None,
) -> str:
    """Render the patch sections for ``preset`` without owning ``mcp-manager``.

    Platform and companion MCP servers are emitted as ``insert`` static
    ``@deepseek-ai/dsh-mcp-client`` rows with ``startupTimeoutMs`` forced so
    employees retain ``mcp-manager`` in their personal volume (ADR-004).
    """
    effective_base_url = (
        _require_http_url(llm_base_url_override)
        if llm_base_url_override is not None
        else preset.llm.base_url
    )
    if llm_api_key_env_override is not None:
        if not _ENV_NAME.fullmatch(llm_api_key_env_override):
            raise ValueError("llm_api_key_env_override must be an environment variable name")
        effective_api_key_env = llm_api_key_env_override
    else:
        effective_api_key_env = preset.llm.api_key_env
    static_mcp_rows = _build_static_mcp_rows(preset, companion_mcps, mcp_startup_timeout_ms)
    document: list[object] = [
        {
            "id": "llm-pi-ai",
            "config": {
                "providers": {
                    preset.llm.route: {
                        "displayName": preset.llm.display_name,
                        "api": preset.llm.api,
                        "baseURL": effective_base_url,
                        "apiKeyEnv": effective_api_key_env,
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
            "id": "plugin-manager",
            "config": {
                "registry": preset.plugin_registry,
                "fallbackRegistries": [],
                "githubConnectionTimeoutMs": _PLUGIN_TIMEOUT_MS,
                "gitTransportTimeoutMs": _PLUGIN_TIMEOUT_MS,
                "detailFetchTimeoutMs": _PLUGIN_TIMEOUT_MS,
            },
        },
        # DSH's own sandbox confines commands (bubblewrap, else Landlock). ``ask`` only
        # prompts on an escalation out of a confining mode, so a preset that turns the
        # sandbox off would never ask: the default must stay a confining one.
        {"id": "sandbox-policy", "config": {"mode": "workspace-write"}},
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
                },
                "defaultPreset": "workspace-write",
            },
        },
        {
            "insert": [
                *static_mcp_rows,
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
    """Pure compiler: role name (plus optional user/companion) in, ``ContainerLaunchSpec`` out."""

    def __init__(self, manager: PresetManager, output_dir: Path) -> None:
        self.manager = manager
        # Layer 4 bind-mounts this path; a relative path would be resolved
        # against the Docker daemon's cwd and fail.
        self.output_dir = output_dir.resolve()

    def render(
        self,
        role: str,
        *,
        user_id: str | None = None,
        companion_mcps: Sequence[CompanionMcpSpec] = (),
        mcp_startup_timeout_ms: int = DEFAULT_MCP_STARTUP_TIMEOUT_MS,
        llm_base_url_override: str | None = None,
        llm_api_key_env_override: str | None = None,
    ) -> ContainerLaunchSpec:
        if companion_mcps and user_id is None:
            raise ValueError("companion_mcps requires user_id")
        loaded = self.manager.load(role)
        patch = render_cordis_patch(
            loaded.preset,
            companion_mcps=companion_mcps,
            mcp_startup_timeout_ms=mcp_startup_timeout_ms,
            llm_base_url_override=llm_base_url_override,
            llm_api_key_env_override=llm_api_key_env_override,
        )
        if user_id is not None:
            if not _USER_ID_RE.fullmatch(user_id):
                raise ValueError("user_id must be a DNS-1123 label")
            destination = (self.output_dir / "users" / user_id).resolve()
            if not destination.is_relative_to(self.output_dir):
                raise ValueError("user patch path escapes output_dir")
        else:
            destination = (self.output_dir / loaded.preset.name).resolve()
        destination.mkdir(parents=True, exist_ok=True)
        # DSH reads these directories and the file as its own unprivileged user,
        # through a read-only bind mount, on hosts where the mode bits are real.
        # ``mkdir`` answers to the gateway's umask, so every level of the path is set.
        for directory in (destination, *destination.parents):
            if not directory.is_relative_to(self.output_dir):
                break
            directory.chmod(0o755)
        patch_path = destination / "cordis.patch.yml"
        _write_atomic(patch_path, patch)
        preset_hash = compute_preset_hash(patch, loaded.skills_dir)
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
            llm_proxy_token_env=llm_api_key_env_override,
            preset_hash=preset_hash,
            companion_token_envs=list(dict.fromkeys(comp.token_env for comp in companion_mcps)),
        )

    def render_for_user(
        self,
        role: str,
        user_id: str,
        *,
        companion_mcps: Sequence[CompanionMcpSpec] = (),
        mcp_startup_timeout_ms: int = DEFAULT_MCP_STARTUP_TIMEOUT_MS,
        llm_base_url_override: str | None = None,
        llm_api_key_env_override: str | None = None,
    ) -> ContainerLaunchSpec:
        """Render a per-user ``cordis.patch.yml`` under ``<output_dir>/users/<user_id>/``."""
        return self.render(
            role,
            user_id=user_id,
            companion_mcps=companion_mcps,
            mcp_startup_timeout_ms=mcp_startup_timeout_ms,
            llm_base_url_override=llm_base_url_override,
            llm_api_key_env_override=llm_api_key_env_override,
        )


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` via a same-directory temp file so readers never see a partial patch.

    ``mkstemp`` answers 0600 for the gateway's own user. DSH reads the patch as
    ``node`` from another container, and a containerised gateway is root on a
    host mount, so there the mode is what DSH gets: unreadable, and the shell
    exits at boot with ``EACCES``. Windows mounts carry no mode bits, which is
    why this only shows with the gateway in a container.
    """
    temporary: Path | None = None
    try:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".cordis-", suffix=".tmp")
        temporary = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
