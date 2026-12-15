"""Pydantic models for a role preset and the launch spec it compiles to.

The cordis field names live in ``injector.py``. This module is the authoring
schema (``preset.yaml``) plus the object layer 4 will consume.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from pathlib import PurePosixPath
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PERSONAL_VOLUME = "/home/node/.dsh"
SKILLS_MOUNT = "/etc/openharness/skills"
PATCH_MOUNT = "/etc/openharness/cordis.patch.yml"
SKILL_ENV = "DSH_BUNDLED_SKILL_DIR"
MCP_CLIENT_PLUGIN = "@deepseek-ai/dsh-mcp-client"
DEFAULT_MCP_STARTUP_TIMEOUT_MS = 4000  # [规划配置值] PIT-022 / ADR-004
PLATFORM_MCP_PREFIX = "platform-"
COMPANION_MCP_PREFIX = "companion-"
_NPX = re.compile(r"\bnpx\b", re.IGNORECASE)
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_BLOCKED_LLM_HOSTS = frozenset({"docker-socket-proxy", "gateway"})
_BLOCKED_LLM_PORTS = frozenset({2375, 2376})


def is_allowed_llm_api_key_env(value: str) -> bool:
    """Only accept dedicated LLM secret env names, never control-plane credentials."""
    if not _ENV_NAME.fullmatch(value):
        return False
    return (
        value.startswith("OPENHARNESS_LLM_")
        or value == "LLM_API_KEY"
        or value.startswith("LLM_API_KEY_")
    )


def validate_llm_base_url(
    value: str,
    *,
    extra_blocked_hosts: set[str] | frozenset[str] | None = None,
    extra_blocked_netlocs: set[tuple[str, int]] | frozenset[tuple[str, int]] | None = None,
) -> str:
    """Require an http(s) URL that does not target Docker control sockets or the gateway itself."""
    cleaned = _require_http_url(value)
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    port = parts.port
    effective_port = port if port is not None else (443 if parts.scheme == "https" else 80)
    blocked_hosts = _BLOCKED_LLM_HOSTS | (extra_blocked_hosts or frozenset())
    if host in blocked_hosts or port in _BLOCKED_LLM_PORTS:
        raise ValueError("base_url cannot target control-plane hosts or Docker ports")
    if extra_blocked_netlocs and (host, effective_port) in extra_blocked_netlocs:
        raise ValueError("base_url cannot target the internal gateway endpoint")
    return cleaned


def prefixed_mcp_name(prefix: str, name: str) -> str:
    """Ensure ``name`` carries ``prefix`` once (used for static MCP isolation)."""
    return name if name.startswith(prefix) else f"{prefix}{name}"


def references_personal_volume(value: str) -> bool:
    """True when ``value`` is the personal volume or a path inside it.

    ``..`` is collapsed first, so ``/home/node/x/../.dsh`` still matches.
    """
    path = value.replace("\\", "/")
    while "//" in path:
        path = path.replace("//", "/")
    if not path.startswith("/"):
        return False
    normalized = posixpath.normpath(path)
    return normalized == PERSONAL_VOLUME or normalized.startswith(PERSONAL_VOLUME + "/")


Effort = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]


class ThinkingSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    protocol: Literal["deepseek", "openai"]
    levels: list[Effort] = Field(min_length=1, max_length=7)
    default: Effort | None = None

    @model_validator(mode="after")
    def _valid_levels(self) -> Self:
        if len(set(self.levels)) != len(self.levels) or not set(self.levels) - {"off"}:
            raise ValueError("思考档位不能重复，且至少选一个开启档位")
        if self.protocol == "deepseek" and set(self.levels) - {"off", "low", "high", "max"}:
            raise ValueError("DeepSeek 仅提供关闭、低、高、最大四档")
        if self.default is not None and self.default not in self.levels:
            raise ValueError("默认思考强度必须是已启用的档位")
        return self


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    context_window: int = Field(gt=0)
    max_tokens: int = Field(gt=0)
    # Omitted keeps DSH's catalog behaviour. False explicitly disables the selector.
    thinking: ThinkingSpec | Literal[False] | None = None


class LlmProviderSpec(BaseModel):
    """One provider route. ``api_key_env`` is an environment variable name, never the key."""

    model_config = ConfigDict(extra="forbid")

    route: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    display_name: str = Field(min_length=1)
    api: Literal["openai-completions"]
    base_url: str
    api_key_env: str
    models: list[ModelSpec] = Field(min_length=1)

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        return validate_llm_base_url(value)

    @field_validator("api_key_env")
    @classmethod
    def _env_name(cls, value: str) -> str:
        if not is_allowed_llm_api_key_env(value):
            raise ValueError("api_key_env must start with OPENHARNESS_LLM_ or LLM_API_KEY")
        return value


class McpServerSpec(BaseModel):
    """LAN MCP. Only ``streamable-http`` is accepted — ``stdio`` / ``npx`` cannot be expressed."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    transport: Literal["streamable-http"]
    url: str
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("transport", mode="before")
    @classmethod
    def _reject_stdio(cls, value: object) -> object:
        if isinstance(value, str) and value.lower() in {"stdio", "sse"}:
            raise ValueError("MCP transport must be streamable-http")
        return value

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        return _require_http_url(value)

    @field_validator("headers")
    @classmethod
    def _single_line_headers(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not key or any(ch in key or ch in item for ch in "\r\n"):
                raise ValueError("MCP headers must be single-line")
        return value


class RolePreset(BaseModel):
    """One ``data/presets/<role>/preset.yaml`` document."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
    display_name: str = Field(min_length=1)
    description: str = ""
    image: str
    skills_dir: str = "skills"
    llm: LlmProviderSpec
    default_provider: str
    default_model: str
    mcp_servers: list[McpServerSpec] = Field(default_factory=list)
    plugin_registry: str | None = None
    plugin_index_url: str | None = None

    @field_validator("image")
    @classmethod
    def _image_token(cls, value: str) -> str:
        if not value or any(ch.isspace() for ch in value):
            raise ValueError("image must be a single token")
        return value

    @field_validator("skills_dir")
    @classmethod
    def _relative_skills(cls, value: str) -> str:
        if "\\" in value or value.startswith("/"):
            raise ValueError("skills_dir must be a relative path inside the preset")
        if ".." in PurePosixPath(value).parts:
            raise ValueError("skills_dir must stay inside the preset directory")
        return value

    @field_validator("plugin_registry", "plugin_index_url", mode="before")
    @classmethod
    def _optional_http_url(cls, value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            return _require_http_url(stripped)
        raise ValueError("must be an http(s) URL")

    @model_validator(mode="after")
    def _consistent_and_safe(self) -> Self:
        if self.default_provider != self.llm.route:
            raise ValueError("default_provider must match llm.route")
        if self.default_model not in {model.id for model in self.llm.models}:
            raise ValueError("default_model is not in the provider model list")
        model_ids = [model.id for model in self.llm.models]
        if len(model_ids) != len(set(model_ids)):
            raise ValueError("model ids must be unique")
        server_names = [server.name for server in self.mcp_servers]
        if len(server_names) != len(set(server_names)):
            raise ValueError("mcp server names must be unique")
        prefixed_names = [
            prefixed_mcp_name(PLATFORM_MCP_PREFIX, name) for name in server_names
        ]
        if len(prefixed_names) != len(set(prefixed_names)):
            raise ValueError("prefixed mcp server names must be unique")
        blob = self.model_dump_json()
        if _NPX.search(blob):
            raise ValueError("npx is forbidden in role presets")
        if PERSONAL_VOLUME in blob:
            raise ValueError("preset must not reference /home/node/.dsh")
        return self


class CompanionMcpSpec(BaseModel):
    """Per-user companion MCP endpoint injected as a static ``dsh-mcp-client`` row."""

    model_config = ConfigDict(extra="forbid")

    slot: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    url: str
    token_env: str = Field(default="OPENHARNESS_COMPANION_TOKEN")
    headers: dict[str, str] = Field(default_factory=dict)
    startup_timeout_ms: int = Field(default=DEFAULT_MCP_STARTUP_TIMEOUT_MS, gt=0)

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        return _require_http_url(value)

    @field_validator("token_env")
    @classmethod
    def _env_name(cls, value: str) -> str:
        if not _ENV_NAME.fullmatch(value):
            raise ValueError("token_env must be an environment variable name, not a token")
        return value

    @field_validator("headers")
    @classmethod
    def _single_line_no_auth_headers(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not key or any(ch in key or ch in item for ch in "\r\n"):
                raise ValueError("MCP headers must be single-line")
            if key.strip().lower() == "authorization":
                raise ValueError("Authorization header is synthesized from token_env via !!js")
        return value

    @model_validator(mode="after")
    def _safe_companion_spec(self) -> Self:
        blob = self.model_dump_json()
        if _NPX.search(blob):
            raise ValueError("npx is forbidden in companion MCP specs")
        if PERSONAL_VOLUME in blob:
            raise ValueError("companion MCP spec must not reference /home/node/.dsh")
        return self


class MountSpec(BaseModel):
    """A read-only bind. Targets inside the personal volume are rejected."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    target: str
    read_only: bool = True

    @model_validator(mode="after")
    def _read_only_and_off_the_home_volume(self) -> Self:
        if not self.read_only:
            raise ValueError("preset mounts must be read-only")
        if not self.target.startswith("/"):
            raise ValueError("mount target must be an absolute container path")
        if references_personal_volume(self.target):
            raise ValueError("refusing to mount over /home/node/.dsh")
        return self


class ContainerLaunchSpec(BaseModel):
    """What layer 4 needs to start a container. No Docker client, no volume writes."""

    model_config = ConfigDict(extra="forbid")

    image: str
    env: dict[str, str]
    mounts: list[MountSpec]
    patch_yaml: str
    patch_path: str
    # Name of the gateway-side variable holding the real upstream key. It is
    # read in the gateway only and never lands in the container.
    llm_api_key_env: str
    # Variable that receives the per-container virtual token (required: a
    # container has no other way to call a model).
    llm_proxy_token_env: str
    preset_hash: str = ""
    companion_token_envs: list[str] = Field(default_factory=list)

    @field_validator("llm_proxy_token_env")
    @classmethod
    def _valid_llm_proxy_token_env(cls, value: str) -> str:
        if not _ENV_NAME.fullmatch(value):
            raise ValueError("llm_proxy_token_env must be an environment variable name")
        return value

    @field_validator("companion_token_envs")
    @classmethod
    def _valid_companion_token_envs(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _ENV_NAME.fullmatch(name):
                raise ValueError("companion_token_envs must hold environment variable names")
        return value

    @model_validator(mode="after")
    def _skills_are_read_only_and_home_is_untouched(self) -> Self:
        if PERSONAL_VOLUME in self.patch_yaml:
            raise ValueError("cordis patch must not reference /home/node/.dsh")
        if _NPX.search(self.patch_yaml):
            raise ValueError("cordis patch must not invoke npx")
        targets = {mount.target for mount in self.mounts}
        if targets != {SKILLS_MOUNT, PATCH_MOUNT}:
            raise ValueError("launch spec may only mount skills and the cordis patch")
        if self.env.get(SKILL_ENV) != SKILLS_MOUNT:
            raise ValueError("DSH_BUNDLED_SKILL_DIR must point at the read-only skills mount")
        for value in self.env.values():
            if references_personal_volume(value):
                raise ValueError("env must not point at /home/node/.dsh")
        if not self.preset_hash:
            self.preset_hash = hashlib.sha256(self.patch_yaml.encode("utf-8")).hexdigest()
        return self


def _require_http_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("must be an http(s) URL")
    return value
