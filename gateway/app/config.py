"""Pydantic Settings — runtime-validated gateway configuration.

Layer-1 invariants:
- ``MAX_BODY_MB`` defaults to ``300`` so Nginx / gateway / DSH stay aligned.
- Startup refuses insecure cookies unless ``ALLOW_INSECURE_COOKIES=true`` is
  set explicitly (prevents accidental plain-HTTP production deploys).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly-validated process settings loaded from env / ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- paths ---
    data_dir: Path = Field(
        default=Path("data"),
        description="Host-mounted control-plane data directory",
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
    docker_concurrency: int = Field(default=4, ge=1)  # [规划配置值]
    docker_host: str | None = Field(
        default=None,
        description="Optional DOCKER_HOST override (e.g. socket-proxy URL)",
    )

    # --- auth (layer 2) ---
    # argon2id preferred after the offline-wheel check; scrypt stays available.
    password_hasher: Literal["argon2id", "scrypt"] = Field(default="argon2id")
    bootstrap_admin_username: str | None = Field(default=None)
    bootstrap_admin_password: str | None = Field(default=None)

    @field_validator("bootstrap_admin_username", "bootstrap_admin_password", mode="before")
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
        return self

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
