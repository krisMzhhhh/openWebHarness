"""Load ``data/presets/<role>/preset.yaml`` and the sibling skills directory."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import ValidationError

from app.presets.schemas import RolePreset

_ROLE_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")


class PresetLoadError(ValueError):
    """The role directory is missing, escapes ``presets_dir``, or is not a preset."""


@dataclass(frozen=True, slots=True)
class LoadedPreset:
    preset: RolePreset
    root: Path
    skills_dir: Path


class PresetManager:
    """Read-only view of the host preset tree. Does not talk to Docker or the database."""

    def __init__(self, presets_dir: Path) -> None:
        self.presets_dir = presets_dir

    def list_roles(self) -> list[str]:
        root = self.presets_dir
        if not root.is_dir():
            return []
        names: list[str] = []
        for child in sorted(root.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_dir() and (child / "preset.yaml").is_file():
                names.append(child.name)
        return names

    def load(self, role: str) -> LoadedPreset:
        if not _ROLE_NAME.fullmatch(role):
            raise PresetLoadError("invalid role name")
        root_dir = self.presets_dir.resolve()
        root = (root_dir / role).resolve()
        if not root.is_relative_to(root_dir):
            raise PresetLoadError("role path escapes presets_dir")
        path = root / "preset.yaml"
        if not path.is_file():
            raise PresetLoadError(f"preset not found: {role}")
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise PresetLoadError(f"cannot read preset YAML: {role}") from exc
        if not isinstance(loaded, dict):
            raise PresetLoadError("preset.yaml must be a mapping")
        try:
            preset = RolePreset.model_validate(loaded)
        except ValidationError as exc:
            raise PresetLoadError(f"invalid preset fields: {role}") from exc
        if preset.name != role:
            raise PresetLoadError("preset name must match its directory")
        skills = (root / preset.skills_dir).resolve()
        if not skills.is_relative_to(root):
            raise PresetLoadError("skills_dir escapes the preset directory")
        if not skills.is_dir():
            raise PresetLoadError("skills directory is missing")
        return LoadedPreset(preset=preset, root=root, skills_dir=skills)
