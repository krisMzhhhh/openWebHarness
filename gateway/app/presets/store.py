"""Role preset release snapshots, Markdown skill validation, and rollback store.

This module stays inside ``app.presets`` and never imports ``docker`` or
database models. All files written under ``data/presets/<role>/`` use
``ensure_readable_dir`` (``0755``) and ``write_atomic`` (``0644``) so a
containerised gateway running as root produces trees readable by DSH's
unprivileged ``node`` user (PIT-030 / PIT-036).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from app.config import DEFAULT_INTERNAL_GATEWAY_URL, LLM_INTERNAL_PATH
from app.presets.fs import ensure_readable_dir, write_atomic
from app.presets.injector import render_cordis_patch
from app.presets.manager import LoadedPreset, PresetLoadError, PresetManager
from app.presets.schemas import LlmProviderSpec, McpServerSpec, ModelSpec, RolePreset

logger = logging.getLogger(__name__)

_RELEASE_RE = re.compile(r"^v([1-9][0-9]*)$")
_ACTIVE_SKILLS_DIR_RE = re.compile(r"^releases/(v[1-9][0-9]*)/skills$")
_UNSET = object()
# Name of a skill directory: a path segment the editor writes, so no separators.
_SKILL_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
# [上游锁定值] DSH drops a skill whose front-matter ``name`` fails this, and only says so
# in a log line nobody sees (``@deepseek-ai/dsh-skill`` ``SKILL_NAME``, dsh-v0.2.2-rc.5,
# PIT-036). The same loader refuses three older spellings of its switches and wants a
# boolean there.
_DSH_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_LEGACY_SKILL_SWITCHES = {
    "disableModelInvocation": "disable-model-invocation",
    "modelInvocable": "disable-model-invocation",
    "userInvocable": "user-invocable",
}
_SKILL_SWITCHES = ("disable-model-invocation", "user-invocable")
_SKILL_FILE = "SKILL.md"

MAX_SKILLS_PER_ROLE = 32
MAX_SKILL_BYTES = 256 * 1024


class PresetEditError(ValueError):
    """Raised when an edited preset, skill Markdown, or rollback target is invalid."""


class ReleaseConflict(PresetEditError):
    """The requested snapshot is not safe to delete."""


@dataclass(frozen=True, slots=True)
class SkillFile:
    name: str
    content: str


@dataclass(frozen=True, slots=True)
class PresetReleaseInfo:
    version: str
    created_at: str
    created_by: str
    note: str
    active: bool
    model_count: int
    mcp_count: int
    skill_count: int


@dataclass(frozen=True, slots=True)
class PresetDetail:
    preset: RolePreset
    skills: list[SkillFile]
    active_version: str | None
    releases: list[PresetReleaseInfo]


def _preset_release_number(version: str) -> int | None:
    match = _RELEASE_RE.fullmatch(version)
    return int(match.group(1)) if match else None


def _preset_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _boolean_like(value: object) -> bool:
    """Whether DSH takes a front-matter switch as a boolean: ``true``/``false``, ``1``/``0``
    (as text too) or the words true/false, yes/no, on/off."""
    if isinstance(value, bool | int | float):
        return value in (0, 1)
    return isinstance(value, str) and (
        value in {"1", "0"} or value.lower() in {"true", "false", "yes", "no", "on", "off"}
    )


def validate_skill_markdown(name: str, content: str) -> str:
    """Validate skill slug, size cap, and the front matter DSH requires (PIT-036).

    Every rule here mirrors the loader in the DSH image: a ``SKILL.md`` that breaks one
    of them is skipped whole, and the only trace is a log line on the container's
    stdout that never says so at startup.
    """
    if not _SKILL_DIR_RE.fullmatch(name):
        raise PresetEditError(
            "技能目录名只能包含小写字母、数字、下划线或连字符，最长 64 字符"
        )
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        raise PresetEditError(f"技能 {name} 内容不能为空")
    if len(normalized.encode("utf-8")) > MAX_SKILL_BYTES:
        raise PresetEditError(f"技能 {name} 超过大小上限（{MAX_SKILL_BYTES // 1024} KiB）")

    # DSH wants the first line, and a later line, to be exactly ``---``.
    lines = normalized.split("\n")
    if lines[0] != "---":
        raise PresetEditError(
            f"技能 {name} 的 SKILL.md 第一行必须是 ---，后面跟含 name 和 description 的 YAML 文件头（PIT-036）"
        )
    closing = next((idx for idx in range(1, len(lines)) if lines[idx] == "---"), None)
    if closing is None:
        raise PresetEditError(
            f"技能 {name} 的 SKILL.md 缺少结束的 --- YAML 文件头分隔线（PIT-036）"
        )
    try:
        frontmatter = yaml.safe_load("\n".join(lines[1:closing]))
    except yaml.YAMLError as exc:
        raise PresetEditError(f"技能 {name} 的 YAML 文件头格式有误（PIT-036）") from exc
    if not isinstance(frontmatter, dict):
        raise PresetEditError(
            f"技能 {name} 的 SKILL.md 必须以包含 name 和 description 的 YAML 文件头开头（PIT-036）"
        )
    fm_name = frontmatter.get("name")
    fm_desc = frontmatter.get("description")
    if not isinstance(fm_name, str) or not fm_name.strip():
        raise PresetEditError(f"技能 {name} 的 YAML 文件头缺少非空 name 字段（PIT-036）")
    if not _DSH_SKILL_NAME_RE.fullmatch(fm_name):
        raise PresetEditError(
            f"技能 {name} 的 YAML 文件头里 name 只能是小写字母和数字，用单个连字符分段（PIT-036）"
        )
    if not isinstance(fm_desc, str) or not fm_desc.strip():
        raise PresetEditError(f"技能 {name} 的 YAML 文件头缺少非空 description 字段（PIT-036）")
    for legacy, current in _LEGACY_SKILL_SWITCHES.items():
        if legacy in frontmatter:
            raise PresetEditError(
                f"技能 {name} 的 YAML 文件头不支持 {legacy}，请改用 {current}（PIT-036）"
            )
    for key in _SKILL_SWITCHES:
        if key in frontmatter and not _boolean_like(frontmatter[key]):
            raise PresetEditError(
                f"技能 {name} 的 YAML 文件头里 {key} 必须是布尔值（PIT-036）"
            )

    if not normalized.endswith("\n"):
        normalized += "\n"
    return normalized


def _dump_preset_yaml(preset: RolePreset) -> str:
    text = yaml.safe_dump(
        preset.model_dump(exclude_none=True),
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=4096,
    )
    if not text.endswith("\n"):
        text += "\n"
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _read_skills_dir(skills_dir: Path) -> list[SkillFile]:
    """The skills the editor can edit: the ``SKILL.md`` of each skill directory.

    DSH reads that file too and treats the directory as the skill's resource base, so
    the rest of it is not dropped but carried into every release (``_carry_over``).
    """
    if not skills_dir.is_dir():
        return []
    skills: list[SkillFile] = []
    for child in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if child.name.startswith(".") or not child.is_dir():
            continue
        skill_md = child / _SKILL_FILE
        if not skill_md.is_file():
            continue
        content = skill_md.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
        skills.append(SkillFile(name=child.name, content=content))
    return skills


def _refuse_symlink(entry: Path) -> None:
    raise PresetEditError(
        f"技能目录里有符号链接（{entry.name}），编辑器无法保存，请先改成普通文件或目录"
    )


def _copy_file(source: Path, target: Path) -> None:
    # ``copyfile`` rather than ``copy2``: the host's mode bits may keep DSH out.
    shutil.copyfile(source, target)
    os.chmod(target, 0o644)


def _copy_tree(source: Path, target: Path, *, stop_at: Path, skip: Path | None = None) -> None:
    """Copy a directory tree as plain readable files; ``skip`` is the one file left to the caller."""
    ensure_readable_dir(target, stop_at=stop_at)
    for path in sorted(source.rglob("*"), key=lambda item: item.as_posix()):
        if path == skip or path.name.startswith("."):
            continue
        if path.is_symlink():
            _refuse_symlink(path)
        copied = target / path.relative_to(source)
        if path.is_dir():
            ensure_readable_dir(copied, stop_at=stop_at)
        elif path.is_file():
            _copy_file(path, copied)


def _carry_over(
    source: Path, target: Path, *, edited: set[str], listed: frozenset[str], stop_at: Path
) -> None:
    """Move into a new release every file of the active skills tree that the editor does not write.

    The editor owns ``<skill>/SKILL.md`` of the skills it lists. The rest of such a skill
    (references, scripts), every entry it never listed and the loose ``.md`` files DSH
    reads as skills cross over unchanged, so publishing never narrows a skill to its
    ``SKILL.md``. A listed skill the editor dropped is left behind on purpose. Symbolic
    links are refused rather than copied: a link does not survive being re-rooted.
    """
    if not source.is_dir():
        return
    for child in sorted(source.iterdir(), key=lambda item: item.name):
        if child.name.startswith("."):
            continue
        if child.is_symlink():
            _refuse_symlink(child)
        copied = target / child.name
        if child.is_dir():
            if child.name in edited:
                _copy_tree(child, copied, stop_at=stop_at, skip=child / _SKILL_FILE)
            elif child.name not in listed:
                _copy_tree(child, copied, stop_at=stop_at)
        elif child.is_file():
            _copy_file(child, copied)


def _validate_skills(raw_skills: list[dict[str, Any]]) -> list[SkillFile]:
    if len(raw_skills) > MAX_SKILLS_PER_ROLE:
        raise PresetEditError(f"技能数量不能超过 {MAX_SKILLS_PER_ROLE} 个")
    validated: list[SkillFile] = []
    seen: set[str] = set()
    for item in raw_skills:
        if not isinstance(item, dict):
            raise PresetEditError("技能格式无效")
        raw_name = item.get("name")
        raw_content = item.get("content")
        if not isinstance(raw_name, str) or not isinstance(raw_content, str):
            raise PresetEditError("技能必须包含字符串类型的 name 与 content")
        clean_name = raw_name.strip()
        if clean_name in seen:
            raise PresetEditError(f"技能名称重复：{clean_name}")
        seen.add(clean_name)
        validated.append(
            SkillFile(name=clean_name, content=validate_skill_markdown(clean_name, raw_content))
        )
    return validated


def _assemble_preset(
    current: RolePreset,
    *,
    display_name: str,
    description: str,
    llm_display_name: str,
    llm_base_url: str,
    llm_api_key_env: str,
    default_model: str,
    models: list[ModelSpec],
    mcp_servers: list[McpServerSpec],
    skills_dir: str,
    plugin_registry: str | None,
    plugin_index_url: str | None,
) -> RolePreset:
    """Build a ``RolePreset`` while keeping host-only fields (``image``, ``route``, ``api``) anchored."""
    return RolePreset.model_validate(
        {
            "name": current.name,
            "display_name": display_name,
            "description": description,
            "image": current.image,
            "skills_dir": skills_dir,
            "llm": LlmProviderSpec(
                route=current.llm.route,
                display_name=llm_display_name,
                api=current.llm.api,
                base_url=llm_base_url,
                api_key_env=llm_api_key_env,
                models=models,
            ).model_dump(),
            "default_provider": current.llm.route,
            "default_model": default_model,
            "mcp_servers": [mcp.model_dump() for mcp in mcp_servers],
            "plugin_registry": plugin_registry,
            "plugin_index_url": plugin_index_url,
        }
    )


def _set_aside(release_dir: Path, reason: str = "incomplete") -> Path:
    """Detach a snapshot atomically. Keep the suffix short for nested Windows paths."""
    return release_dir.rename(
        release_dir.with_name(f".{reason}-{release_dir.name}-{uuid.uuid4().hex[:10]}")
    )


def _read_release_floor(releases_root: Path) -> int:
    floor = releases_root / ".last-deleted"
    if not floor.is_file():
        return 0
    try:
        value = int(floor.read_text(encoding="ascii").strip())
        return value if value > 0 else 0
    except (OSError, ValueError):
        logger.warning("ignoring unreadable release floor file: %s", floor)
        return 0


class PresetStore:
    """Thread-safe release snapshot manager over ``data/presets/<role>/``."""

    def __init__(
        self,
        manager: PresetManager,
        *,
        llm_base_url: str = DEFAULT_INTERNAL_GATEWAY_URL + LLM_INTERNAL_PATH,
    ) -> None:
        self.manager = manager
        self._llm_base_url = llm_base_url
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def _role_lock(self, role: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(role)
            if lock is None:
                lock = threading.Lock()
                self._locks[role] = lock
            return lock

    @staticmethod
    def active_version_of(preset: RolePreset) -> str | None:
        match = _ACTIVE_SKILLS_DIR_RE.fullmatch(preset.skills_dir)
        return match.group(1) if match else None

    @staticmethod
    def read_skills(loaded: LoadedPreset) -> list[SkillFile]:
        return _read_skills_dir(loaded.skills_dir)

    @staticmethod
    def _complete_release(directory: Path) -> bool:
        # meta.json is written last. A crash after preset.yaml is still a partial release.
        return (directory / "skills").is_dir() and all(
            (directory / name).is_file() for name in ("preset.yaml", "cordis.patch.yml", "meta.json")
        )

    def _release_dirs(self, role_root: Path) -> list[tuple[int, str, Path]]:
        releases_root = role_root / "releases"
        if not releases_root.is_dir():
            return []
        found: list[tuple[int, str, Path]] = []
        for child in releases_root.iterdir():
            if not child.is_dir():
                continue
            num = _preset_release_number(child.name)
            if num is None:
                continue
            if self._complete_release(child):
                found.append((num, child.name, child))
        found.sort(key=lambda item: item[0], reverse=True)
        return found

    def _list_releases(self, loaded: LoadedPreset, active_version: str | None) -> list[PresetReleaseInfo]:
        items: list[PresetReleaseInfo] = []
        for _, version, release_dir in self._release_dirs(loaded.root):
            meta: dict[str, Any] = {}
            meta_path = release_dir / "meta.json"
            if meta_path.is_file():
                try:
                    raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(raw_meta, dict):
                        meta = raw_meta
                except (OSError, ValueError):
                    meta = {}

            model_count = meta.get("model_count")
            mcp_count = meta.get("mcp_count")
            skill_count = meta.get("skill_count")
            if not all(isinstance(v, int) for v in (model_count, mcp_count, skill_count)):
                try:
                    raw_yaml = yaml.safe_load((release_dir / "preset.yaml").read_text(encoding="utf-8"))
                    snap = RolePreset.model_validate(raw_yaml)
                    model_count = len(snap.llm.models)
                    mcp_count = len(snap.mcp_servers)
                    skill_count = len(_read_skills_dir(release_dir / "skills"))
                except Exception:  # noqa: BLE001
                    model_count = model_count if isinstance(model_count, int) else 0
                    mcp_count = mcp_count if isinstance(mcp_count, int) else 0
                    skill_count = skill_count if isinstance(skill_count, int) else 0

            items.append(
                PresetReleaseInfo(
                    version=version,
                    created_at=str(meta.get("created_at") or ""),
                    created_by=str(meta.get("created_by") or ""),
                    note=str(meta.get("note") or ""),
                    active=version == active_version,
                    model_count=model_count,
                    mcp_count=mcp_count,
                    skill_count=skill_count,
                )
            )
        return items

    def list_summaries(self) -> list[dict[str, object]]:
        """Every role. One whose preset does not load is listed with the reason, never
        hidden: repairing it is one of the reasons to open the editor."""
        summaries: list[dict[str, object]] = []
        for role in self.manager.list_roles():
            try:
                loaded = self.manager.load(role)
                skills = self.read_skills(loaded)
                releases = self._release_dirs(loaded.root)
            except Exception as exc:  # noqa: BLE001 — one broken role must not hide the others
                reason = str(exc) if isinstance(exc, PresetLoadError) else type(exc).__name__
                logger.warning("preset role %s cannot be loaded: %s", role, reason)
                summaries.append({"name": role, "error": reason})
                continue
            summaries.append(
                {
                    "name": loaded.preset.name,
                    "display_name": loaded.preset.display_name,
                    "description": loaded.preset.description,
                    "active_version": self.active_version_of(loaded.preset),
                    "model_count": len(loaded.preset.llm.models),
                    "mcp_count": len(loaded.preset.mcp_servers),
                    "skill_count": len(skills),
                    "release_count": len(releases),
                }
            )
        return summaries

    def get_detail(self, role: str) -> PresetDetail:
        loaded = self.manager.load(role)
        return PresetDetail(
            preset=loaded.preset,
            skills=self.read_skills(loaded),
            active_version=self.active_version_of(loaded.preset),
            releases=self._list_releases(loaded, self.active_version_of(loaded.preset)),
        )

    def _write_release_snapshot(
        self,
        *,
        role_root: Path,
        version: str,
        preset: RolePreset,
        skills: list[SkillFile],
        created_by: str,
        note: str,
        carry_over_from: Path | None = None,
        listed: frozenset[str] = frozenset(),
    ) -> PresetReleaseInfo:
        release_dir = (role_root / "releases" / version).resolve()
        if not release_dir.is_relative_to(role_root):
            raise PresetEditError("release path escapes role directory")
        # The number is always one past the last complete release, so anything already
        # here is what a publish left behind when it stopped midway. It is moved aside,
        # not built on: reusing the directory would mix its half-written skills into
        # this one.
        if release_dir.exists():
            _set_aside(release_dir)
        skills_dir = release_dir / "skills"
        ensure_readable_dir(skills_dir, stop_at=role_root)
        if carry_over_from is not None:
            _carry_over(
                carry_over_from,
                skills_dir,
                edited={skill.name for skill in skills},
                listed=listed,
                stop_at=role_root,
            )
        for skill in skills:
            skill_subdir = skills_dir / skill.name
            ensure_readable_dir(skill_subdir, stop_at=role_root)
            write_atomic(skill_subdir / _SKILL_FILE, skill.content, prefix=".skill-")

        snapshot_preset = preset.model_copy(update={"skills_dir": f"releases/{version}/skills"})
        patch_yaml = render_cordis_patch(snapshot_preset, llm_base_url=self._llm_base_url)
        created_at = _preset_now_iso()
        meta = {
            "version": version,
            "created_at": created_at,
            "created_by": created_by,
            "note": note,
            "model_count": len(snapshot_preset.llm.models),
            "mcp_count": len(snapshot_preset.mcp_servers),
            "skill_count": len(skills),
        }
        write_atomic(release_dir / "preset.yaml", _dump_preset_yaml(snapshot_preset), prefix=".preset-")
        write_atomic(release_dir / "cordis.patch.yml", patch_yaml, prefix=".cordis-")
        write_atomic(
            release_dir / "meta.json",
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
            prefix=".meta-",
        )
        return PresetReleaseInfo(
            version=version,
            created_at=created_at,
            created_by=created_by,
            note=note,
            active=False,
            model_count=len(snapshot_preset.llm.models),
            mcp_count=len(snapshot_preset.mcp_servers),
            skill_count=len(skills),
        )

    def publish(
        self,
        role: str,
        *,
        display_name: str,
        description: str,
        llm_display_name: str,
        default_model: str,
        models: list[dict[str, Any]],
        mcp_servers: list[dict[str, Any]],
        skills: list[dict[str, Any]],
        actor: str,
        note: str = "",
        llm_base_url: str | None = None,
        llm_api_key_env: str | None = None,
        plugin_registry: Any = _UNSET,
        plugin_index_url: Any = _UNSET,
    ) -> tuple[PresetReleaseInfo, PresetDetail]:
        """Validate, snapshot, and atomically advance ``<role>/preset.yaml`` to a new release."""
        with self._role_lock(role):
            loaded = self.manager.load(role)
            validated_skills = _validate_skills(skills)
            resolved_base_url = (
                llm_base_url.strip() if isinstance(llm_base_url, str) else loaded.preset.llm.base_url
            )
            resolved_key_env = (
                llm_api_key_env.strip()
                if isinstance(llm_api_key_env, str)
                else loaded.preset.llm.api_key_env
            )
            resolved_registry = (
                loaded.preset.plugin_registry
                if plugin_registry is _UNSET
                else (plugin_registry.strip() or None if isinstance(plugin_registry, str) else None)
            )
            resolved_index_url = (
                loaded.preset.plugin_index_url
                if plugin_index_url is _UNSET
                else (plugin_index_url.strip() or None if isinstance(plugin_index_url, str) else None)
            )
            try:
                candidate = _assemble_preset(
                    loaded.preset,
                    display_name=display_name,
                    description=description,
                    llm_display_name=llm_display_name,
                    llm_base_url=resolved_base_url,
                    llm_api_key_env=resolved_key_env,
                    default_model=default_model,
                    models=[ModelSpec.model_validate(item) for item in models],
                    mcp_servers=[McpServerSpec.model_validate(item) for item in mcp_servers],
                    skills_dir=loaded.preset.skills_dir,
                    plugin_registry=resolved_registry,
                    plugin_index_url=resolved_index_url,
                )
            except ValidationError as exc:
                raise PresetEditError(str(exc)) from exc

            # Only a skill that had a SKILL.md may be dropped by leaving it out of the edit.
            listed = frozenset(skill.name for skill in self.read_skills(loaded))
            existing_releases = self._release_dirs(loaded.root)
            active = self.active_version_of(loaded.preset)
            if active and not any(version == active for _, version, _ in existing_releases):
                raise PresetEditError(f"当前版本 {active} 不完整，请先修复快照")
            if not existing_releases:
                self._write_release_snapshot(
                    role_root=loaded.root,
                    version="v1",
                    preset=loaded.preset,
                    skills=self.read_skills(loaded),
                    created_by="system",
                    note="初始版本备份",
                    carry_over_from=loaded.skills_dir,
                    listed=listed,
                )
                max_num = 1
            else:
                max_num = existing_releases[0][0]

            max_num = max(max_num, _read_release_floor(loaded.root / "releases"))
            next_version = f"v{max_num + 1}"
            next_preset = candidate.model_copy(update={"skills_dir": f"releases/{next_version}/skills"})
            published = self._write_release_snapshot(
                role_root=loaded.root,
                version=next_version,
                preset=next_preset,
                skills=validated_skills,
                created_by=actor,
                note=note.strip(),
                carry_over_from=loaded.skills_dir,
                listed=listed,
            )
            write_atomic(
                loaded.root / "preset.yaml",
                _dump_preset_yaml(next_preset),
                prefix=".preset-",
            )
            detail = self.get_detail(role)
            published_active = PresetReleaseInfo(
                version=published.version,
                created_at=published.created_at,
                created_by=published.created_by,
                note=published.note,
                active=True,
                model_count=published.model_count,
                mcp_count=published.mcp_count,
                skill_count=published.skill_count,
            )
            return published_active, detail

    def delete_release(self, role: str, *, version: str) -> None:
        """Remove a complete historical snapshot after the runtime mount check."""
        number = _preset_release_number(version)
        if number is None:
            raise PresetEditError("无效的版本号")
        with self._role_lock(role):
            loaded = self.manager.load(role)
            root = loaded.root / "releases"
            target = root / version
            if loaded.root != self.manager.presets_dir.resolve() / role or target.resolve() != target:
                raise PresetEditError("快照路径异常")
            active = self.active_version_of(loaded.preset)
            if not active or not self._complete_release(root / active):
                raise ReleaseConflict("无法确认当前生效快照，请先检查角色预设")
            if active == version or loaded.skills_dir.is_relative_to(target):
                raise ReleaseConflict("不能删除当前生效版本")
            if not self._complete_release(target):
                raise PresetLoadError(f"release not found: {version}")
            # A rollback can leave the highest number inactive. Never reuse its ID.
            floor = root / ".last-deleted"
            if number > _read_release_floor(root):
                write_atomic(floor, str(number))
            # Detach atomically so rollback can never see a partially removed tree.
            detached = _set_aside(target, "deleted")
        shutil.rmtree(detached)

    def rollback(self, role: str, *, version: str) -> PresetDetail:
        """Point ``<role>/preset.yaml`` back to a snapshot under ``releases/<version>/``."""
        if _preset_release_number(version) is None:
            raise PresetEditError("无效的版本号")
        with self._role_lock(role):
            loaded = self.manager.load(role)
            release_dir = (loaded.root / "releases" / version).resolve()
            if not release_dir.is_relative_to(loaded.root):
                raise PresetEditError("版本路径越界")
            snapshot_yaml_path = release_dir / "preset.yaml"
            if not self._complete_release(release_dir):
                raise PresetEditError(f"版本 {version} 不存在")
            try:
                raw = yaml.safe_load(snapshot_yaml_path.read_text(encoding="utf-8"))
                snapshot = RolePreset.model_validate(raw)
            except (OSError, UnicodeError, yaml.YAMLError, ValidationError) as exc:
                raise PresetEditError(f"版本 {version} 快照损坏") from exc

            try:
                restored = _assemble_preset(
                    loaded.preset,
                    display_name=snapshot.display_name,
                    description=snapshot.description,
                    llm_display_name=snapshot.llm.display_name,
                    llm_base_url=snapshot.llm.base_url,
                    llm_api_key_env=snapshot.llm.api_key_env,
                    default_model=snapshot.default_model,
                    models=snapshot.llm.models,
                    mcp_servers=snapshot.mcp_servers,
                    skills_dir=f"releases/{version}/skills",
                    plugin_registry=snapshot.plugin_registry,
                    plugin_index_url=snapshot.plugin_index_url,
                )
            except ValidationError as exc:
                raise PresetEditError(f"版本 {version} 校验失败") from exc

            write_atomic(
                loaded.root / "preset.yaml",
                _dump_preset_yaml(restored),
                prefix=".preset-",
            )
            return self.get_detail(role)
