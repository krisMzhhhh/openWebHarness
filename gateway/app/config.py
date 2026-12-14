"""Pydantic Settings — runtime-validated gateway configuration.

Layer-1 invariants:
- ``MAX_BODY_MB`` defaults to ``300`` so Nginx / gateway / DSH stay aligned.
- Startup refuses insecure cookies unless ``ALLOW_INSECURE_COOKIES=true`` is
  set explicitly (prevents accidental plain-HTTP production deploys).
- Layer-4 runtime guardrails: user containers join ``DOCKER_NETWORK`` and
  publish no port, so the gateway itself has to be attached to that network.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)
from pydantic_settings.sources.utils import parse_env_vars

# Defaults of ``deploy/docker-compose.dev.yml``: its network and its gateway service name.
DEFAULT_DOCKER_NETWORK = "openharness"  # [规划配置值]
DEFAULT_INTERNAL_GATEWAY_URL = "http://gateway:8080"  # [规划配置值]
# Where containers reach the built-in LLM forwarding proxy.
LLM_INTERNAL_PATH = "/internal/llm/v1"
# The one credential a container holds for model calls. Defined here, in a
# module nothing else in ``app`` depends on: ``app.presets`` reads it while
# rendering a patch, and reaching into ``app.llm_proxy`` for it would close an
# import cycle through ``app.runtime.base``.
LLM_TOKEN_ENV = "OPENHARNESS_LLM_TOKEN"

_NETWORK_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
_SLOT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# Same shapes docker-py's ``parse_bytes`` accepts: ``2147483648``, ``2g``, ``512mb``.
_MEMORY_SIZE = re.compile(r"^\d+(?:[kmgt]|kb|mb|gb|tb)?$", re.IGNORECASE)
_COMPOSE_FIXED_ENV_NAMES = frozenset(
    {"COOKIE_SECURE", "ALLOW_INSECURE_COOKIES", "MAX_BODY_MB", "DATA_DIR", "DOCKER_HOST"}
)


class Settings(BaseSettings):
    """Strongly-validated process settings loaded from the process environment.

    No ``.env`` file is read: a containerised gateway gets every setting from
    ``deploy/.env`` through Compose, and a file read from the working directory
    would be a second, invisible source.
    """

    model_config = SettingsConfigDict(extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Compose overrides identical names only. Pydantic folds case by default,
        # so restore these values from their exact spellings in the original environment.
        assert isinstance(env_settings, EnvSettingsSource)
        fixed_names = {env_settings.env_prefix + name for name in _COMPOSE_FIXED_ENV_NAMES}
        folded_names = {name.lower() for name in fixed_names}
        exact_values = parse_env_vars(
            {name: value for name, value in os.environ.items() if name in fixed_names},
            case_sensitive=env_settings.case_sensitive,
            ignore_empty=env_settings.env_ignore_empty,
            parse_none_str=env_settings.env_parse_none_str,
        )
        other_values = {
            name: value
            for name, value in env_settings.env_vars.items()
            if name.lower() not in folded_names
        }
        env_settings.env_vars = {**other_values, **exact_values}
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    # --- paths ---
    data_dir: Path = Field(
        default=Path("data"),
        description="Host-mounted control-plane data directory",
    )
    host_data_dir: str | None = Field(
        default=None,
        description=(
            "Host path corresponding to DATA_DIR when the gateway runs inside "
            "a container (DooD)"
        ),
    )
    database_url: str | None = Field(
        default=None,
        description="SQLAlchemy async URL; defaults to sqlite under data_dir",
    )
    presets_dir: Path | None = Field(
        default=None,
        description="Role preset root; defaults to <data_dir>/presets",
    )

    # --- HTTP / cookies ---
    brand_name: str = Field(
        default="OpenWebHarness",
        max_length=64,
        description=(
            "The deployment's name on the sign-in, sign-up, waiting, error and console pages"
        ),
    )
    max_body_mb: int = Field(default=300, ge=1)  # [规划配置值] align Nginx + DSH
    cookie_secure: bool = Field(default=False)
    allow_insecure_cookies: bool = Field(default=False)
    session_ttl_days: int = Field(default=7, ge=1)  # [规划配置值]
    cookie_name: str = Field(default="openharness_session")
    host_cookie_name: str = Field(default="__Host-openharness_session")

    # --- probes ---
    readyz_timeout_seconds: float = Field(default=2.0, gt=0)  # [上游默认配置]

    # --- identity / capacity (owned by Settings; consumed by later layers) ---
    max_user_len: int = Field(default=59, ge=1)  # [上游锁定值]
    max_running_containers: int = Field(default=5, ge=1)  # [规划配置值]
    idle_stop_minutes: int = Field(default=30, ge=1)  # [规划配置值]
    stopped_remove_hours: int = Field(default=24, ge=1)  # [规划配置值]
    reaper_interval_seconds: int = Field(default=60, ge=1)  # [规划配置值]
    audit_retention_days: int = Field(default=30, ge=1)  # [规划配置值]
    container_runs_retention_days: int = Field(default=90, ge=1)  # [规划配置值]
    # --- Layer 13a ops & storage alerts ---
    disk_warn_used_percent: int = Field(default=80, ge=1, le=99)  # [规划配置值]
    disk_crit_used_percent: int = Field(default=90, ge=2, le=100)  # [规划配置值]
    volume_warn_mb: int = Field(default=2048, ge=1)  # [规划配置值]
    volume_scan_enabled: bool = Field(default=True)  # [规划配置值]
    volume_scan_interval_minutes: int = Field(default=60, ge=5)  # [规划配置值]
    volume_scan_cooldown_seconds: int = Field(default=300, ge=10)  # [规划配置值]
    volume_probe_timeout_seconds: float = Field(default=30.0, gt=0)  # [规划配置值]
    volume_probe_image: str | None = Field(
        default=None,
        description="Optional image override for the read-only volume probe helper container",
    )
    # Off = every container keeps running until it is stopped by hand. This is
    # the degrade switch for a DSH whose session/list answer the gateway cannot
    # parse: the reaper then never sleeps anything (Fail-Closed), and turning it
    # off saves the probe entirely.
    reaper_enabled: bool = Field(default=True)
    # Bound on one POST /api/session/list, the cookie handshake included.
    session_probe_timeout_seconds: float = Field(default=5.0, gt=0)  # [上游默认配置]
    docker_concurrency: int = Field(default=4, ge=1)  # [规划配置值]
    docker_host: str | None = Field(
        default=None,
        description="Optional DOCKER_HOST override (e.g. socket-proxy URL)",
    )

    # --- runtime (layer 4) ---
    docker_network: str = Field(
        default=DEFAULT_DOCKER_NETWORK,
        description=(
            "User-defined Docker network: every user container joins it and the "
            "gateway dials containers by name there, so the gateway is attached to it too"
        ),
    )
    container_memory: str = Field(default="2g")  # [规划配置值]
    container_cpus: float = Field(default=2, gt=0)  # [规划配置值]
    container_pids_limit: int = Field(default=256, ge=1)  # [规划配置值]
    container_log_max_size: str = Field(default="10m")  # [规划配置值] 10 MB x 3
    container_log_max_file: int = Field(default=3, ge=1)  # [规划配置值]
    container_start_timeout_seconds: float = Field(default=120, gt=0)  # [上游锁定值]
    docker_call_timeout_seconds: float = Field(default=15, gt=0)
    container_stop_timeout_seconds: int = Field(default=10, ge=1)  # SIGTERM grace
    public_origin: str | None = Field(
        default=None,
        description=(
            "Browser-facing origin such as https://portal.local; containers get "
            "DSH_PUBLIC_URL=<origin>/u/<user>/ and DSH_TRUSTED_HOSTS=<host>"
        ),
    )
    # The image bakes DSH_TELEMETRY_MODE=OFF, which is outside the DSH enum and
    # makes session-telemetry-otel fail to activate; launch overrides it.
    container_telemetry_mode: Literal["DISABLED", "FEEDBACK_ONLY"] = Field(default="DISABLED")

    # --- companion / internal endpoints (layer 10+) ---
    gateway_secret: str | None = Field(
        default=None,
        description=(
            "HMAC secret for deriving per-container tokens (auto-persisted under "
            "DATA_DIR/.gateway_secret when unset)"
        ),
    )
    internal_gateway_url: str = Field(
        default=DEFAULT_INTERNAL_GATEWAY_URL,
        description=(
            "Gateway origin as containers reach it on DOCKER_NETWORK "
            "(never PUBLIC_ORIGIN)"
        ),
    )
    companion_slots: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("fs", "browser"),
        description="Enabled local companion MCP slots (Layer 10a fs + 10b browser)",
    )
    companion_download_url: str | None = Field(
        default=None,
        description=(
            "Where employees download the local companion package; the launching "
            "page links to it when set and tells them to ask the administrator otherwise"
        ),
    )

    # --- llm metering proxy (layer 11) ---
    # Forwarding and auth are always on: a container only ever holds the virtual
    # token, so this switch decides metering alone.
    llm_metering_enabled: bool = Field(
        default=True,
        description=(
            "Off skips the quota check and books no usage row on "
            f"{LLM_INTERNAL_PATH}/...; forwarding and auth are unchanged"
        ),
    )
    llm_upstream_timeout_seconds: float = Field(
        default=300.0,
        gt=0,
        description="Read timeout for upstream LLM streaming/non-streaming responses",
    )
    llm_usage_flush_timeout_seconds: float = Field(
        default=3.0,
        gt=0,
        description="Lifespan shutdown budget (seconds) to flush completed usage events",
    )
    llm_quota_utc_offset_hours: int = Field(
        default=0,
        ge=-12,
        le=14,
        description="UTC offset hours for daily/monthly quota window boundaries",
    )

    # --- auth (layer 2) ---
    # argon2id preferred after the offline-wheel check; scrypt stays available.
    password_hasher: Literal["argon2id", "scrypt"] = Field(default="argon2id")
    bootstrap_admin_id_number: str | None = Field(default=None)
    bootstrap_admin_password: str | None = Field(default=None)

    # --- self-service sign-up (layer 12) ---
    registration_enabled: bool = Field(
        default=True,  # [规划配置值]
        description=(
            "Off closes /register: no page, no link on the login page, and a POST to it answered 403"
        ),
    )
    registration_default_role: str = Field(
        default="default",  # [规划配置值]
        min_length=1,
        description=(
            "Role given to an account created at /register. Sign-up stays closed "
            "while it names no loadable preset"
        ),
    )
    registration_requires_approval: bool = Field(
        default=True,  # [规划配置值]
        description=(
            "On, an account created at /register cannot log in until an administrator "
            "enables it in the console"
        ),
    )

    @field_validator(
        "bootstrap_admin_id_number",
        "bootstrap_admin_password",
        "host_data_dir",
        "gateway_secret",
        "companion_download_url",
        "volume_probe_image",
        mode="before",
    )
    @classmethod
    def _blank_bootstrap_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("max_body_mb")
    @classmethod
    def _body_must_cover_dsh_upload(cls, value: int) -> int:
        # Upstream sample gateway defaults to 32 MiB; we must not regress. [上游锁定值]
        if value < 300:
            raise ValueError(
                "MAX_BODY_MB must be >= 300 to stay aligned with Nginx and DSH "
                f"(got {value})"
            )
        return value

    @model_validator(mode="after")
    def _resolve_paths_and_cookie_policy(self) -> Settings:
        self.data_dir = self.data_dir.expanduser().resolve()
        if self.presets_dir is None:
            self.presets_dir = self.data_dir / "presets"
        else:
            self.presets_dir = self.presets_dir.expanduser().resolve()
        if self.database_url is None:
            db_path = (self.data_dir / "openharness.db").as_posix()
            self.database_url = f"sqlite+aiosqlite:///{db_path}"
        if not self.cookie_secure and not self.allow_insecure_cookies:
            raise ValueError(
                "Refusing to start with insecure cookies: set COOKIE_SECURE=true "
                "(preferred with HTTPS) or explicitly ALLOW_INSECURE_COOKIES=true "
                "for local HTTP debugging"
            )
        if self.disk_crit_used_percent <= self.disk_warn_used_percent:
            raise ValueError(
                "DISK_CRIT_USED_PERCENT must be strictly greater than DISK_WARN_USED_PERCENT"
            )
        return self

    @field_validator("brand_name", mode="before")
    @classmethod
    def _brand_name_is_one_trimmed_line(cls, value: object) -> object:
        # ``BRAND_NAME=`` means "not set", so the default applies.
        if not isinstance(value, str):
            return value
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("BRAND_NAME must be one line without control characters")
        return value.strip() or cls.model_fields["brand_name"].default

    @field_validator("docker_network", "internal_gateway_url", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object, info: ValidationInfo) -> object:
        # ``VAR=`` in an env file means "not set", so the default applies.
        if isinstance(value, str) and not value.strip():
            return cls.model_fields[info.field_name].default
        return value

    @field_validator("docker_network")
    @classmethod
    def _network_name(cls, value: str) -> str:
        if not _NETWORK_NAME.fullmatch(value):
            raise ValueError("DOCKER_NETWORK must be a Docker network name")
        return value

    @field_validator("container_memory")
    @classmethod
    def _memory_is_a_size(cls, value: str) -> str:
        if not _MEMORY_SIZE.fullmatch(value.strip()):
            raise ValueError("CONTAINER_MEMORY must be a size such as 2g or 512m")
        return value.strip().lower()

    @field_validator("public_origin")
    @classmethod
    def _origin_without_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.netloc
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
        ):
            raise ValueError("PUBLIC_ORIGIN must be an origin such as https://portal.local")
        # A trailing slash would double up in ``<origin>/u/<user>/``.
        return f"{parts.scheme}://{parts.netloc}"

    @field_validator("gateway_secret")
    @classmethod
    def _gateway_secret_min_len(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if len(stripped) < 16:
            raise ValueError("GATEWAY_SECRET must be at least 16 characters")
        return stripped

    @field_validator("internal_gateway_url")
    @classmethod
    def _internal_gateway_origin(cls, value: str) -> str:
        parts = urlsplit(value.strip())
        if (
            parts.scheme not in {"http", "https"}
            or not parts.netloc
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "INTERNAL_GATEWAY_URL must be an origin such as http://gateway:8080"
            )
        return f"{parts.scheme}://{parts.netloc}"

    @field_validator("companion_download_url")
    @classmethod
    def _download_url_is_http(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value.strip())
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("COMPANION_DOWNLOAD_URL must be an http(s) URL")
        return value.strip()

    @field_validator("companion_slots", mode="before")
    @classmethod
    def _parse_companion_slots(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            raw_items = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_items = [str(item).strip() for item in value if str(item).strip()]
        else:
            raise ValueError("COMPANION_SLOTS must be a comma-separated string or list")
        deduped: list[str] = []
        for item in raw_items:
            if not _SLOT_NAME.fullmatch(item):
                raise ValueError(f"invalid companion slot name: {item!r}")
            if item not in deduped:
                deduped.append(item)
        return tuple(deduped)

    @property
    def llm_internal_base_url(self) -> str:
        """Container-facing base URL of the LLM forwarding proxy, the ``baseURL`` of every patch."""
        return f"{self.internal_gateway_url}{LLM_INTERNAL_PATH}"

    @property
    def public_host(self) -> str | None:
        """Authority of ``public_origin`` as the browser sends it in ``Host``."""
        if self.public_origin is None:
            return None
        return urlsplit(self.public_origin).netloc

    @property
    def max_body_bytes(self) -> int:
        return self.max_body_mb * 1024 * 1024

    @property
    def effective_cookie_name(self) -> str:
        return self.host_cookie_name if self.cookie_secure else self.cookie_name


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached process-wide settings singleton."""
    return Settings()


def clear_settings_cache() -> None:
    """Drop cached settings (tests / hot-reload)."""
    get_settings.cache_clear()
