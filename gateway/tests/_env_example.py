"""``deploy/.env.dev.example``: the template of the stack's one configuration file.

Compose reads ``deploy/.env`` for its ``${...}`` values and hands the whole file
to the gateway, so every gateway setting has to be named there, and every name
there has to be real. These helpers let a test read the template, or load it with
its commented settings switched on.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = REPO_ROOT / "deploy" / ".env.dev.example"
COMPOSE = REPO_ROOT / "deploy" / "docker-compose.dev.yml"

# Names in the example that are not gateway settings. Compose uses the first four
# for its own services; DockerBackend reads the sub-key from the process
# environment directly rather than through ``Settings``.
NOT_SETTINGS = frozenset(
    {
        "NGINX_HTTPS_PORT",
        "NGINX_HTTP_PORT",
        "NGINX_IMAGE",
        "DOCKER_SOCKET_PROXY_IMAGE",
        "OPENHARNESS_LLM_SUBKEY",
    }
)

# Gateway settings the example deliberately does not offer. The compose file
# writes the first five as fixed values, which win over the file. The last two
# follow the image's layout, where presets and the database live under DATA_DIR.
NOT_IN_EXAMPLE = frozenset(
    {
        "COOKIE_SECURE",
        "ALLOW_INSECURE_COOKIES",
        "MAX_BODY_MB",
        "DATA_DIR",
        "DOCKER_HOST",
        "PRESETS_DIR",
        "DATABASE_URL",
    }
)

_ACTIVE = re.compile(r"^([A-Z][A-Z0-9_]*)=")
_COMMENTED = re.compile(r"^#\s*([A-Z][A-Z0-9_]*)=(.*)$")


def named_keys() -> list[str]:
    """Every variable the example sets or offers, in file order, each once."""
    keys: list[str] = []
    for line in EXAMPLE.read_text(encoding="utf-8").splitlines():
        match = _COMMENTED.match(line) or _ACTIVE.match(line)
        if match and match.group(1) not in keys:
            keys.append(match.group(1))
    return keys


def commented_settings() -> dict[str, str]:
    """The settings the example offers as commented defaults: name to stated value."""
    pairs: dict[str, str] = {}
    for line in EXAMPLE.read_text(encoding="utf-8").splitlines():
        match = _COMMENTED.match(line)
        if match and match.group(1) not in pairs:
            pairs[match.group(1)] = match.group(2)
    return pairs


def activated(tmp_path: Path) -> Path:
    """A copy of the example with every commented setting switched on."""
    lines = [
        _COMMENTED.sub(r"\1=\2", line)
        for line in EXAMPLE.read_text(encoding="utf-8").splitlines()
    ]
    target = tmp_path / "env-activated"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def fixed_compose_keys() -> set[str]:
    """Gateway variables the compose file sets to a fixed value, not from the file."""
    text = COMPOSE.read_text(encoding="utf-8")
    gateway = text[text.index("  gateway:") : text.index("  nginx:")]
    return {
        name
        for name, value in re.findall(r"^\s{6}([A-Z][A-Z0-9_]+):\s*(.+)$", gateway, re.MULTILINE)
        if "${" not in value
    }
