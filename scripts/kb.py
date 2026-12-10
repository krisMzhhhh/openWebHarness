#!/usr/bin/env python3
"""OpenWebHarness Knowledge Base CLI wrapper (Obsidian CLI first, rg/local fallback).

Designed to scale cleanly from dozens to thousands of docs/wiki/ and docs/wiki/pitfalls/ notes:
- Primary engine: Official Obsidian CLI (Obsidian v1.12+, e.g. `obsidian` or Windows `Obsidian.com`)
  leveraging Obsidian's live inverted index, metadata properties, graph queries (`backlinks`,
  `links`, `orphans`, `unresolved`, `deadends`), and link-preserving `move`/`rename`.
- Vault addressing: every git worktree of this repo has a `docs/` vault with the same name, which
  the CLI cannot tell apart. `kb.py` therefore addresses the vault by the id Obsidian registers
  per vault folder (`obsidian.json`), and only falls back to the name.
- Safe degraded fallback: For read-only `search` and `lint` (plus link-neutral `append`/`create`) in
  headless Linux/CI, when Obsidian Desktop is closed, or when this worktree's vault cannot be
  addressed, gracefully degrades to local files while REFUSING destructive `move`/`rename`
  operations that would break [[wikilinks]].
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Callable, NamedTuple, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
VAULT_ROOT = REPO_ROOT / "docs"
WIKI_ROOT = VAULT_ROOT / "wiki"
INDEX_FILE = VAULT_ROOT / "index.md"
INDEX_MAX_LINES = 100
# Past this many live notes a category gets its own ``索引-*.md`` page instead of
# the map. For pitfalls ``sync`` creates that page; lint only warns for the others.
CATEGORY_INDEX_MAX = 20
CATEGORY_INDEX_PREFIX = "索引-"
# AGENTS.md + docs/status.md + docs/index.md are read at every cold start.
COLD_START_MAX_CHARS = 5000
COLD_START_FILES = (REPO_ROOT / "AGENTS.md", VAULT_ROOT / "status.md", INDEX_FILE)
SEVERITY_LABELS = {"high": "高", "medium": "中", "low": "低"}  # most severe first
SEVERITY_ORDER = {key: rank for rank, key in enumerate(SEVERITY_LABELS)}
# ``sync`` renders the pit table and every card's “动手前必读的坑” list from pit
# Frontmatter between these markers; ``lint`` reports a block left stale.
PIT_CATEGORY_PAGE = WIKI_ROOT / "pitfalls" / f"{CATEGORY_INDEX_PREFIX}踩坑.md"
PIT_TABLE_START = "<!-- kb:pit-table:start -->"
PIT_TABLE_END = "<!-- kb:pit-table:end -->"
PITS_START = re.compile(r'^<!-- kb:pits:start layers="([^"]*)" -->$')
PITS_END = "<!-- kb:pits:end -->"

REQUIRED_WIKI_KEYS = ("type", "layer", "status", "sources", "tags", "code_paths", "updated")
PITFALL_KEYS = ("error_sig", "affects", "severity")
CLI_UNAVAILABLE_MARKERS = (
    "unable to find obsidian",
    "command line interface is not enabled",
    "make sure obsidian is running",
)


def find_obsidian_cli() -> str | None:
    """Locate official Obsidian CLI executable across Windows/macOS/Linux."""
    env_bin = os.environ.get("OBSIDIAN_CLI")
    if env_bin and Path(env_bin).exists():
        return env_bin

    found = shutil.which("obsidian")
    if found:
        return found

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            Path(local_app) / "Programs" / "obsidian" / "Obsidian.com",
            Path(local_app) / "Obsidian" / "Obsidian.com",
        ]
        for cand in candidates:
            if cand.exists():
                return str(cand)
    return None


def _run_raw(cmd: Sequence[str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _is_cli_unavailable(proc: subprocess.CompletedProcess[str]) -> str | None:
    combined = f"{proc.stdout}\n{proc.stderr}".strip()
    lower = combined.lower()
    for marker in CLI_UNAVAILABLE_MARKERS:
        if marker in lower:
            return combined
    if proc.returncode != 0 and not proc.stdout.strip() and proc.stderr.strip():
        return proc.stderr.strip()
    return None


VAULT_MISMATCH = "同名仓库歧义"
VAULT_CLOSED = "仓库未在 Obsidian 中打开"


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(path))


def _same_folder(actual: str | Path, target: str) -> bool:
    """True when ``actual`` names the folder already normalised into ``target``."""
    try:
        return _norm(Path(actual).resolve()) == target
    except OSError:
        return False


def _registry_file() -> Path:
    """Obsidian's per-user vault registry (``obsidian.json``) for this platform."""
    override = os.environ.get("OBSIDIAN_REGISTRY")
    if override:
        return Path(override)
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home()) / "obsidian" / "obsidian.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "obsidian" / "obsidian.json"
    return Path.home() / ".config" / "obsidian" / "obsidian.json"


def _registry_entries() -> list[tuple[str, str, float]]:
    """``(id, path, last_opened)`` per vault Obsidian has registered, most recent first.

    Obsidian gives every vault a unique 16-hex id the first time it is opened and records
    it with the folder. The registry is an internal file with no published format, so any
    problem reading it just yields no entries and the name-based fallback takes over.
    """
    try:
        data = json.loads(_registry_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = [
        (vault_id, str(vault["path"]), float(vault.get("ts") or 0))
        for vault_id, vault in (data.get("vaults") or {}).items()
        if isinstance(vault, dict) and vault.get("path")
    ]
    return sorted(entries, key=lambda entry: entry[2], reverse=True)


def _registered_ids(target: str) -> list[str]:
    return [vault_id for vault_id, path, _ in _registry_entries() if _same_folder(path, target)]


def _parse_vaults(output: str) -> list[tuple[str, str]]:
    """``(name, path)`` per line of ``vaults verbose``; ``path`` is '' if absent."""
    entries: list[tuple[str, str]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = re.split(r"\t+|\s{2,}", line.strip(), maxsplit=1)
        entries.append((parts[0].strip(), parts[1].strip() if len(parts) == 2 else ""))
    return entries


def _cli_vault_info(cli_bin: str, vault: str) -> tuple[str | None, str | None]:
    """``(path, problem)`` as the CLI sees ``vault=<vault>``; exactly one of them is set.

    This is the ground truth for where a command would land. The registry only says which
    folder an id was bound to; only the running app can say whether it can serve it now.
    """
    proc = _run_raw([cli_bin, f"vault={vault}", "vault"])
    problem = _is_cli_unavailable(proc)
    if problem:
        return None, problem
    for line in proc.stdout.splitlines():
        key, _, value = line.partition("\t")
        if key.strip() == "path" and value.strip():
            return value.strip(), None
    return None, (proc.stderr.strip() or proc.stdout.strip() or f"vault {vault} not found")


def _closed_error(unopened: str, problem: str) -> str:
    return (
        f"{VAULT_CLOSED}：当前工作树的 `docs/` 已登记为 Obsidian 仓库 id `{unopened}`，"
        f"但 CLI 现在无法通过它定位到该目录（{problem}）。"
    )


def _mismatch_error(label: str, actual: str | None) -> str:
    where = f"指向 `{actual}`" if actual else "无法确认指向哪一个"
    return f"{VAULT_MISMATCH}：`{label}` {where}，而不是当前工作树的 `{VAULT_ROOT}`。"


def _confirm_target(
    cli_bin: str, vault: str, target: str, *, label: str, explicit: bool
) -> tuple[str | None, str | None]:
    """Let the running app confirm where ``vault=<vault>`` lands before anything uses it.

    ``label`` names how the vault was asked for. An explicit ``--vault`` is the user's own
    choice and is honoured with a warning even when it lands elsewhere; anything else
    must land on this worktree's ``docs/`` or resolution fails, because ``move`` /
    ``rename`` rewrite links in whichever vault they land on.
    """
    actual, problem = _cli_vault_info(cli_bin, vault)
    if actual is None:
        return None, problem
    if _same_folder(actual, target):
        return vault, None
    if explicit:
        print(f"[WARN] `{label}` 指向 {actual}，而不是当前工作树的 {VAULT_ROOT}", file=sys.stderr)
        return vault, None
    return None, _mismatch_error(label, actual)


def _resolve_requested(
    cli_bin: str, requested: str, target: str, *, explicit: bool
) -> tuple[str | None, str | None]:
    """``--vault`` / ``OBSIDIAN_VAULT``: an id or a name, whichever the app resolves."""
    label = f"--vault {requested}" if explicit else f"OBSIDIAN_VAULT={requested}"
    return _confirm_target(cli_bin, requested, target, label=label, explicit=explicit)


def _resolve_automatic(cli_bin: str, target: str) -> tuple[str | None, str | None]:
    """This worktree's vault by registry id first, then by a name the CLI confirms."""
    unopened: tuple[str, str] | None = None
    for vault_id in _registered_ids(target):
        actual, problem = _cli_vault_info(cli_bin, vault_id)
        if actual is not None:
            if _same_folder(actual, target):
                return vault_id, None
            problem = f"该 id 现在指向 `{actual}`"
        elif any(marker in problem.lower() for marker in CLI_UNAVAILABLE_MARKERS):
            return None, problem  # the app itself is unreachable: nothing else can work
        if unopened is None:
            unopened = (vault_id, problem)
    if unopened is not None:
        return None, _closed_error(*unopened)

    probe = _run_raw([cli_bin, "vaults", "verbose"])
    problem = _is_cli_unavailable(probe)
    if problem:
        return None, problem

    entries = _parse_vaults(probe.stdout)
    names = [name for name, _ in entries]
    vault = next((name for name, path in entries if path and _same_folder(path, target)), None)
    if vault is None:
        # Fallback substring check in case the format is `name (path)` or similar.
        for line in probe.stdout.splitlines():
            if target in _norm(line):
                token = re.split(r"\t+|\s{2,}", line, maxsplit=1)[0].strip()
                if token:
                    vault = token
                    break
    if vault is None:
        vault = next((candidate for candidate in ("openWebHarness", "docs") if candidate in names), None)
    if vault is None:
        return (
            None,
            f"Obsidian CLI 已连接，但未在已注册仓库中找到 `{VAULT_ROOT}`。\n"
            f"请在 Obsidian 中选择「打开本地仓库」并指向 `{VAULT_ROOT}`，"
            f"或设置环境变量 OBSIDIAN_VAULT=<仓库 id 或名称>。\n"
            f"当前已注册仓库输出：\n{probe.stdout.strip() or '(空)'}",
        )

    # Reached only when no id is registered for this folder, so the name is a guess
    # that has to land here before it may be used, duplicated or not.
    vault, err = _confirm_target(cli_bin, vault, target, label=f"vault={vault}", explicit=False)
    if err:
        err += "当前工作树的 `docs/` 没有登记仓库 id（可能从未在 Obsidian 中打开）。"
    return vault, err


def resolve_vault(cli_bin: str, explicit_vault: str | None) -> tuple[str | None, str | None]:
    """Return ``(vault_ref, error)``; ``vault_ref`` is what follows ``vault=`` on the CLI.

    Resolution order: ``--vault`` / ``OBSIDIAN_VAULT`` (id or name), the registry id of
    the vault at ``<repo>/docs``, then a name the CLI confirms lands there. Every path is
    confirmed against the running app, because ``move`` / ``rename`` rewrite links in
    whichever vault they land on. Only an explicit ``--vault`` skips that check (with a
    warning); with no way to address this worktree's vault, ``(None, reason)`` is returned
    so callers degrade to local files.
    """
    target = _norm(VAULT_ROOT.resolve())
    requested = explicit_vault or os.environ.get("OBSIDIAN_VAULT")
    if requested is not None:
        return _resolve_requested(cli_bin, requested, target, explicit=explicit_vault is not None)
    return _resolve_automatic(cli_bin, target)


def run_obsidian(
    cli_bin: str,
    vault: str,
    args: Sequence[str],
) -> subprocess.CompletedProcess[str]:
    cmd = [cli_bin, f"vault={vault}", *args]
    return _run_raw(cmd)


def _print_proc(proc: subprocess.CompletedProcess[str]) -> None:
    if proc.stdout:
        print(proc.stdout.rstrip())
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)


def _cli_failure(proc: subprocess.CompletedProcess[str]) -> str | None:
    """The failure the Obsidian CLI reported, or ``None`` when it reported none.

    The CLI prints ``Error: …`` for every failure — a missing parameter, an unknown
    command, a note not found — and still exits with 0, so the exit code alone cannot
    tell a failed ``rename`` from a done one (PIT-044). Only the first non-empty line
    counts: a note whose body merely starts a sentence with ``Error:`` must not turn a
    successful ``read`` or ``search`` into a failure.
    """
    for stream in (proc.stdout, proc.stderr):
        first = next((line.strip() for line in stream.splitlines() if line.strip()), "")
        if first.startswith("Error:"):
            return first
    return None


def _exit_code(proc: subprocess.CompletedProcess[str]) -> int:
    """The CLI's exit code, turned into ``1`` when the CLI reported a failure but exited 0."""
    if proc.returncode == 0:
        failure = _cli_failure(proc)
        if failure:
            print(f"[ERROR] Obsidian 命令行报错，按失败处理：{failure}", file=sys.stderr)
            return 1
    return proc.returncode


def _fallback_search(query: str, rel_path: str, limit: int, with_context: bool) -> int:
    """Degraded read-only search using rg (or pure Python) when Obsidian CLI is unavailable."""
    search_root = VAULT_ROOT / rel_path if rel_path else VAULT_ROOT
    if not search_root.exists():
        print(f"[ERROR] 目录不存在: {search_root}", file=sys.stderr)
        return 2

    # Strip Obsidian query operators for basic fallback keyword matching
    terms = [
        t
        for t in re.findall(r'"([^"]+)"|(\S+)', query)
        for t in (t[0] or t[1],)
        if not t.startswith(("path:", "-path:", "tag:", "["))
    ]
    pattern = "|".join(re.escape(t) for t in terms) if terms else re.escape(query)

    rg_bin = shutil.which("rg")
    if rg_bin:
        cmd = [rg_bin, "-i", "-n" if with_context else "-l", pattern, str(search_root)]
        proc = _run_raw(cmd)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()][:limit]
        for ln in lines:
            print(ln)
        return 0 if lines else 1

    # Pure Python fallback if rg is also absent
    rx = re.compile(pattern, re.IGNORECASE)
    hits: list[str] = []
    for md in sorted(search_root.rglob("*.md")):
        text = md.read_text(encoding="utf-8", errors="replace")
        rel = md.relative_to(VAULT_ROOT).as_posix()
        if with_context:
            for idx, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{rel}:{idx}: {line.strip()}")
                    if len(hits) >= limit:
                        break
        elif rx.search(text):
            hits.append(rel)
        if len(hits) >= limit:
            break
    for h in hits:
        print(h)
    return 0 if hits else 1


def _parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    block = text[3:end]
    result: dict[str, str] = {}
    current_key: str | None = None
    for line in block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")) and ":" in line:
            k, v = line.split(":", 1)
            current_key = k.strip()
            result[current_key] = v.strip()
        elif current_key and line.lstrip().startswith("- "):
            prev = result.get(current_key, "")
            item = line.lstrip()[2:].strip()
            result[current_key] = f"{prev}\n{item}".strip() if prev else item
    return result


def _frontmatter_list(value: str) -> list[str]:
    """Items of a Frontmatter list, inline (``[a, b]``) or one ``- item`` per line."""
    items = re.split(r"[,\n]+", value.strip().strip("[]")) if value.strip() else []
    return [item.strip().strip("'\"") for item in items if item.strip().strip("'\"")]


def _format_affects(numbers: Iterable[int]) -> str:
    """``04、05、10`` style used by the pit table; runs of 3+ collapse to ``09~13``."""
    ordered = sorted(numbers)
    labels: list[str] = []
    start = 0
    while start < len(ordered):
        end = start
        while end + 1 < len(ordered) and ordered[end + 1] == ordered[end] + 1:
            end += 1
        if end - start >= 2:
            labels.append(f"{ordered[start]:02d}~{ordered[end]:02d}")
        else:
            labels.extend(f"{number:02d}" for number in ordered[start : end + 1])
        start = end + 1
    return "、".join(labels)


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _read_lines(path: Path) -> tuple[list[str], bool]:
    """``(lines, crlf)``; ``lines`` keeps a trailing ``""`` after the final newline."""
    raw = path.read_bytes().decode("utf-8")
    return raw.replace("\r\n", "\n").split("\n"), "\r\n" in raw


def _write_lines(path: Path, lines: list[str], crlf: bool = False) -> None:
    with path.open("w", encoding="utf-8", newline="\r\n" if crlf else "\n") as handle:
        handle.write("\n".join(lines))


def _is_category_index(md: Path) -> bool:
    return md.stem.startswith(CATEGORY_INDEX_PREFIX)


def _layer_numbers(values: list[str]) -> set[int]:
    """Layer ids such as ``04-runtime`` as their two-digit numbers."""
    return {int(value[:2]) for value in values if value[:2].isdigit()}


def _card_marker(card: Path) -> list[str] | None:
    """Layer ids in the card's ``kb:pits`` marker; ``None`` when it has no block."""
    match = next((found for line in _read_lines(card)[0] if (found := PITS_START.match(line))), None)
    return match.group(1).split() if match else None


def _layer_ids() -> set[str]:
    """Layer ids the cards declare: in their ``kb:pits`` marker or, for a card that
    carries none (a pre-check list, a roadmap), in ``layer``. ``affects`` must use these.
    """
    ids = {"cross-cutting"}
    for card in sorted((WIKI_ROOT / "layers").glob("*.md")):
        own = _parse_frontmatter(card.read_text(encoding="utf-8")).get("layer", "")
        declared = _card_marker(card)
        ids |= set(declared) if declared else {own} - {""}
    return ids


class _Pit(NamedTuple):
    stem: str
    title: str  # the H1 without its ``PIT-NNN：`` prefix
    rank: int  # high = 0
    severity: str
    affects: frozenset[int]
    number: int


def _pit_notes() -> list[tuple[Path, str, dict[str, str]]]:
    """``(path, text, Frontmatter)`` of every ``PIT-*.md`` note."""
    notes: list[tuple[Path, str, dict[str, str]]] = []
    for md in sorted((WIKI_ROOT / "pitfalls").glob("PIT-*.md")):
        text = md.read_text(encoding="utf-8")
        notes.append((md, text, _parse_frontmatter(text)))
    return notes


def _is_superseded(fm: dict[str, str]) -> bool:
    return fm.get("status") == "superseded"


def _is_retired(fm: dict[str, str]) -> bool:
    """A note nobody has to read any more: ``superseded`` (replaced, kept for old
    links) or ``resolved`` (no longer applies, e.g. fixed upstream).
    """
    return fm.get("status") in ("superseded", "resolved")


def _pit_entries() -> list[_Pit]:
    """Pit notes that still describe a pit to beware of, most severe first, then by number.

    Retired notes are left out: they are not must-read and do not count.
    """
    entries: list[_Pit] = []
    for md, text, fm in _pit_notes():
        if _is_retired(fm):
            continue
        heading = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), md.stem)
        number = re.match(r"PIT-(\d+)", md.stem)
        severity = fm.get("severity", "")
        entries.append(
            _Pit(
                stem=md.stem,
                title=heading.partition("：")[2].strip() or heading,
                rank=SEVERITY_ORDER.get(severity, len(SEVERITY_ORDER)),
                severity=SEVERITY_LABELS.get(severity, severity),
                affects=frozenset(_layer_numbers(_frontmatter_list(fm.get("affects", "")))),
                number=int(number.group(1)) if number else 10**6,
            )
        )
    entries.sort(key=lambda entry: (entry.rank, entry.number))
    return entries


def _render_pit_table(pits: list[_Pit]) -> list[str]:
    """Map lines for every pit still to beware of, then the retired notes, which stay
    on the map only so that their old links resolve."""
    lines = ["| 坑 | 严重度 | 影响层 |", "| :--- | :---: | :--- |"]
    lines += [f"| [[{pit.stem}]] | {pit.severity} | {_format_affects(pit.affects)} |" for pit in pits]
    retired = (("resolved", "已修复或不再适用（`status: resolved`）："), ("superseded", "已取代（只留作旧链接的跳转）："))
    for status, lead in retired:
        stems = [md.stem for md, _, fm in _pit_notes() if fm.get("status") == status]
        if stems:
            lines += ["", lead + "、".join(f"[[{stem}]]" for stem in stems)]
    return lines


def _render_layer_pits(pits: list[_Pit], layers: list[str]) -> list[str]:
    """Card lines for the pits that touch any of ``layers``."""
    wanted = _layer_numbers(layers)
    return [f"- [[{pit.stem}]] — {pit.title}" for pit in pits if pit.affects & wanted]


def _pit_category_page() -> Path:
    """The pitfalls category page: the one a person made by hand, or the canonical name."""
    pages = sorted((WIKI_ROOT / "pitfalls").glob(f"{CATEGORY_INDEX_PREFIX}*.md"))
    return pages[0] if len(pages) == 1 else PIT_CATEGORY_PAGE


def _pit_table_targets(pits: list[_Pit]) -> list[tuple[Path, list[str]]]:
    """``(file, generated lines)`` for the pit table: on the map until the category
    outgrows it, then on the category page with a one-line pointer on the map.
    The page, once there, is never folded back.
    """
    page = _pit_category_page()
    if not page.exists() and len(pits) <= CATEGORY_INDEX_MAX:
        return [(INDEX_FILE, _render_pit_table(pits))]
    return [
        (page, _render_pit_table(pits)),
        (INDEX_FILE, [f"- [[{page.stem}]]：全部坑笔记的坑表（{len(pits)} 篇）"]),
    ]


def _card_blocks(pits: list[_Pit]) -> list[tuple[Path, int, list[str]]]:
    """``(card, index of its ``kb:pits`` marker line, generated lines)`` per card."""
    blocks = []
    for card in sorted((WIKI_ROOT / "layers").glob("*.md")):
        for index, line in enumerate(_read_lines(card)[0]):
            match = PITS_START.match(line)
            if match:
                blocks.append((card, index, _render_layer_pits(pits, match.group(1).split())))
                break
    return blocks


def _block_end(lines: list[str], first: int, end_marker: str) -> int:
    """Index of the ``end_marker`` line after ``first``; ``-1`` when it is missing."""
    try:
        return lines.index(end_marker, first + 1)
    except ValueError:
        return -1


def _splice(lines: list[str], first: int, end_marker: str, body: list[str]) -> list[str] | None:
    """``lines`` with whatever sits after line ``first`` up to ``end_marker`` replaced by ``body``."""
    last = _block_end(lines, first, end_marker)
    if last == -1:
        return None
    return lines[: first + 1] + body + lines[last:]


def _new_category_page() -> list[str]:
    return [
        "---",
        "type: index",
        f"updated: {date.today().isoformat()}",
        "---",
        "",
        "# 踩坑索引（`wiki/pitfalls/`）",
        "",
        "> 由 `python scripts/kb.py sync` 生成，不要手工编辑；新增或改动坑笔记后重新运行它。",
        "",
        PIT_TABLE_START,
        PIT_TABLE_END,
        "",
    ]


def cmd_sync(_args: argparse.Namespace) -> int:
    """Rewrite every ``kb:`` block from pit Frontmatter; prints each file it changes."""
    pits = _pit_entries()
    targets = _pit_table_targets(pits)
    changed: list[str] = []

    for card, first, body in _card_blocks(pits):
        lines, crlf = _read_lines(card)
        new_lines = _splice(lines, first, PITS_END, body)
        if new_lines is not None and new_lines != lines:
            _write_lines(card, new_lines, crlf)
            changed.append(_rel(card))

    if len(targets) == 2:  # the table lives on the category page
        page = _pit_category_page()
        created = not page.exists()
        if created:
            _write_lines(page, _new_category_page())
        lines, crlf = _read_lines(page)
        if PIT_TABLE_START in lines:
            new_lines = _splice(lines, lines.index(PIT_TABLE_START), PIT_TABLE_END, targets[0][1])
        else:  # a hand-written page gets the block appended
            while lines and lines[-1] == "":
                lines.pop()
            new_lines = lines + ["", PIT_TABLE_START, *targets[0][1], PIT_TABLE_END, ""]
        page_changed = new_lines != lines
        if page_changed:
            today = date.today().isoformat()
            new_lines = [f"updated: {today}" if line.startswith("updated:") else line for line in new_lines]
            _write_lines(page, new_lines, crlf)
        if created or page_changed:
            changed.append(_rel(page) + ("（新建）" if created else ""))

    if not INDEX_FILE.exists():
        print(f"[ERROR] 缺少 {_rel(INDEX_FILE)}", file=sys.stderr)
        return 1
    lines, crlf = _read_lines(INDEX_FILE)
    if PIT_TABLE_START not in lines:
        print(f"[ERROR] {_rel(INDEX_FILE)} 缺少 `{PIT_TABLE_START}` 标记", file=sys.stderr)
        return 1
    new_lines = _splice(lines, lines.index(PIT_TABLE_START), PIT_TABLE_END, targets[-1][1])
    if new_lines is not None and new_lines != lines:
        _write_lines(INDEX_FILE, new_lines, crlf)
        changed.append(_rel(INDEX_FILE))

    if changed:
        print("已更新：" + "、".join(changed))
    else:
        print("已是最新：地图坑表与各开发卡的“动手前必读的坑”都与坑笔记的 Frontmatter 一致。")
    return 0


def _local_lint_checks() -> tuple[list[str], list[str], dict[str, int]]:
    """Run structural checks that Obsidian CLI alone does not cover (frontmatter, L0 cap, [待实测])."""
    errors: list[str] = []
    warnings: list[str] = []

    all_files = sorted(WIKI_ROOT.rglob("*.md")) if WIKI_ROOT.exists() else []
    # A category index page (``索引-*.md``) is a map page like index.md, not a note.
    notes = [md for md in all_files if not _is_category_index(md)]
    stats = {
        "wiki_total": len(notes),
        "pitfalls_total": 0,
        "pending_markers": 0,
        "index_lines": 0,
    }

    if INDEX_FILE.exists():
        index_text = INDEX_FILE.read_text(encoding="utf-8")
        index_lines = len(index_text.splitlines())
        stats["index_lines"] = index_lines
        if index_lines > INDEX_MAX_LINES:
            errors.append(
                f"docs/index.md 超出 L0 封顶预算：{index_lines} 行 > {INDEX_MAX_LINES} 行"
                f"（某一类超过 {CATEGORY_INDEX_MAX} 篇时，拆出该类的 `{CATEGORY_INDEX_PREFIX}*.md` 索引页）"
            )
    else:
        index_text = ""
        errors.append("缺少 docs/index.md")

    # A category index page (``索引-*.md``) carries its category's entries once that
    # category outgrows the map; a note is on the map when either one links it.
    category_indexes: dict[Path, str] = {}
    for page in sorted(WIKI_ROOT.rglob(f"{CATEGORY_INDEX_PREFIX}*.md")):
        category_indexes[page.parent] = (
            category_indexes.get(page.parent, "") + page.read_text(encoding="utf-8")
        )
        if f"[[{page.stem}]]" not in index_text:
            warnings.append(f"{_rel(page)}: 类索引页未在地图登记 `[[{page.stem}]]`")

    # A layer id exists once a card declares it; anything else in ``layer`` or
    # ``affects`` is a typo that would silently drop a pit from a card's list.
    layer_ids = _layer_ids()

    live_per_category: dict[Path, int] = {}
    for md in notes:
        rel = md.relative_to(VAULT_ROOT).as_posix()
        text = md.read_text(encoding="utf-8")
        fm = _parse_frontmatter(text)
        missing = [k for k in REQUIRED_WIKI_KEYS if k not in fm]
        if missing:
            errors.append(f"{rel}: 缺少必填 Frontmatter 字段 {missing}")

        # A retired note (superseded or resolved) is kept only as a target for old links.
        retired = _is_retired(fm)
        if not retired:
            live_per_category[md.parent] = live_per_category.get(md.parent, 0) + 1

        if "pitfalls" in md.parts and not retired:
            stats["pitfalls_total"] += 1
            lacking = [key for key in PITFALL_KEYS if not fm.get(key)]
            if lacking:
                warnings.append(
                    f"{rel}: 坑笔记缺少 `{lacking}`（按报错检索、按层召回与地图登记都靠它们）"
                )
            severity = fm.get("severity", "")
            if severity and severity not in SEVERITY_LABELS:
                warnings.append(f"{rel}: `severity: {severity}` 应为 high / medium / low")
            unknown = [value for value in _frontmatter_list(fm.get("affects", "")) if value not in layer_ids]
            if unknown:
                warnings.append(f"{rel}: `affects` 里的 {unknown} 不是任何开发卡声明的层 id，这些层将看不到这篇")

        if fm.get("layer") and fm["layer"] not in layer_ids:
            warnings.append(f"{rel}: `layer: {fm['layer']}` 不是任何开发卡声明的层 id")

        stats["pending_markers"] += text.count("[待实测]")

        if f"[[{md.stem}]]" not in index_text and f"[[{md.stem}]]" not in category_indexes.get(md.parent, ""):
            warnings.append(
                f"{rel}: 未在地图登记 `[[{md.stem}]]`"
                f"（docs/index.md 或本目录的 `{CATEGORY_INDEX_PREFIX}*.md`）"
            )

        # Validate code_paths format (report only if repo already has code directories)
        if (REPO_ROOT / "gateway").exists() and fm.get("code_paths"):
            for cp in fm["code_paths"].splitlines():
                cp_clean = cp.strip().strip("'\"")
                if cp_clean and not any(ch in cp_clean for ch in "*{}"):
                    if not (REPO_ROOT / cp_clean).exists():
                        warnings.append(f"{rel}: code_paths 指向路径尚不存在 `{cp_clean}`")

    for directory, count in sorted(live_per_category.items()):
        if count > CATEGORY_INDEX_MAX and directory not in category_indexes:
            how = "（`python scripts/kb.py sync` 会自动建）" if directory.name == "pitfalls" else ""
            warnings.append(
                f"{directory.relative_to(VAULT_ROOT).as_posix()}: 已有 {count} 篇，超过 "
                f"{CATEGORY_INDEX_MAX} 篇，应拆出 `{CATEGORY_INDEX_PREFIX}*.md` 索引页{how}"
            )

    # What ``sync`` generates must equal what it would render from Frontmatter now.
    pits = _pit_entries()
    stale = "与坑笔记的 `severity` / `affects` 对不上，运行 `python scripts/kb.py sync`"
    for card, first, body in _card_blocks(pits):
        lines = _read_lines(card)[0]
        last = _block_end(lines, first, PITS_END)
        if last == -1 or lines[first + 1 : last] != body:
            warnings.append(f"{_rel(card)}: “动手前必读的坑”清单{stale}")
    for target, body in _pit_table_targets(pits):
        if not target.exists():
            continue
        lines = _read_lines(target)[0]
        first = lines.index(PIT_TABLE_START) if PIT_TABLE_START in lines else -1
        last = _block_end(lines, first, PIT_TABLE_END) if first != -1 else -1
        if last == -1 or lines[first + 1 : last] != body:
            warnings.append(f"{_rel(target)}: 坑表{stale}")

    # Two branches can each claim the next free number.
    numbers: dict[str, list[str]] = {}
    for md, _, _ in _pit_notes():
        number = re.match(r"PIT-(\d+)", md.stem)
        if number:
            numbers.setdefault(number.group(1), []).append(md.stem)
    for stems in numbers.values():
        if len(stems) > 1:
            warnings.append(f"PIT 编号重复：{stems}（后来者用 `python scripts/kb.py rename` 改号，再运行 `sync`）")

    for card in sorted((WIKI_ROOT / "layers").glob("*.md")):
        marker = _card_marker(card)
        numbered = re.match(r"(\d{2})(?:-(\d{2}))?", card.stem)
        development = numbered is not None and numbered.group(1) not in ("00", "99")
        if marker is None:
            if development:
                warnings.append(
                    f"{_rel(card)}: 开发卡缺少 `kb:pits` 标记块"
                    "（照其他开发卡的“动手前必读的坑”补上，再运行 `python scripts/kb.py sync`）"
                )
        elif numbered and _layer_numbers(marker) != set(
            range(int(numbered.group(1)), int(numbered.group(2) or numbered.group(1)) + 1)
        ):
            warnings.append(
                f"{_rel(card)}: 标记块的 layers 与文件名不一致"
                f"（文件名覆盖第 {numbered.group(0)} 层，标记里是 \"{' '.join(marker)}\"）"
            )

    cold_start_chars = sum(
        len(re.sub(r"\s", "", path.read_text(encoding="utf-8")))
        for path in COLD_START_FILES
        if path.exists()
    )
    stats["cold_start_chars"] = cold_start_chars
    if cold_start_chars > COLD_START_MAX_CHARS:
        names = "、".join(path.relative_to(REPO_ROOT).as_posix() for path in COLD_START_FILES)
        warnings.append(
            f"冷启动文件（{names}）共 {cold_start_chars} 个非空白字符，"
            f"超过 {COLD_START_MAX_CHARS}"
        )

    return errors, warnings, stats


def _degraded_link_checks() -> tuple[list[str], list[str]]:
    """Fallback wikilink / orphan check when Obsidian CLI is offline."""
    all_mds = sorted(VAULT_ROOT.rglob("*.md"))
    stems = {p.stem for p in all_mds}
    incoming: dict[str, int] = {p.stem: 0 for p in all_mds}
    unresolved: list[str] = []

    link_rx = re.compile(r"\[\[([^\]|#]+)")
    for md in all_mds:
        rel = md.relative_to(VAULT_ROOT).as_posix()
        text = md.read_text(encoding="utf-8")
        # Ignore fenced code blocks and inline code spans (matching Obsidian's parser)
        cleaned = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
        cleaned = re.sub(r"`[^`\n]+`", "", cleaned)
        for match in link_rx.finditer(cleaned):
            target = match.group(1).strip()
            target_stem = Path(target).stem
            if target_stem not in stems:
                unresolved.append(f"{rel} -> [[{target}]]")
            elif target_stem != md.stem:
                incoming[target_stem] += 1

    orphans = [
        p.relative_to(VAULT_ROOT).as_posix()
        for p in all_mds
        if "wiki" in p.parts and incoming.get(p.stem, 0) == 0
    ]
    return unresolved, orphans


def cmd_status(args: argparse.Namespace) -> int:
    cli_bin = find_obsidian_cli()
    print(f"Vault Path : {VAULT_ROOT}")
    print(f"CLI Binary : {cli_bin or 'NOT FOUND'}")
    if not cli_bin:
        print("Status     : DEGRADED (未找到官方 Obsidian CLI，请升级 Obsidian >= 1.12.4 并启用 CLI)")
        return 1
    vault, err = resolve_vault(cli_bin, args.vault)
    if err or not vault:
        print("Status     : DEGRADED")
        print(f"Reason     : {err}")
        if err.startswith((VAULT_MISMATCH, VAULT_CLOSED)):
            print(
                "Fix Hint   : Obsidian CLI 按名称分不清多个 git worktree 的同名 `docs/`，kb.py 优先用 Obsidian\n"
                f"             登记的仓库 id 寻址（登记表：{_registry_file()}）。id 只在该目录于 Obsidian 中\n"
                "             打开过之后才存在，且 CLI 只能操作当前打开着的仓库。请在 Obsidian 中打开\n"
                f"             `{VAULT_ROOT}` 后重试；在此之前 kb.py 只按路径读写当前工作树。"
            )
        else:
            print(
                "Fix Hint   : 1) 打开 Obsidian -> Settings -> General -> Advanced -> 开启 Command line interface 并点击 Register CLI;\n"
                "             2) 在 Obsidian 中以本地仓库打开本项目的 `docs/` 目录。"
            )
        return 1
    addressed_as = "id" if any(vault_id == vault for vault_id, _, _ in _registry_entries()) else "name"
    print(f"Vault Ref  : {vault} ({addressed_as})")
    print(f"CLI Target : {_cli_vault_info(cli_bin, vault)[0] or '(unknown)'}")
    print("Status     : OK (Obsidian CLI 已就绪)")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    cli_bin = find_obsidian_cli()
    if cli_bin:
        vault, err = resolve_vault(cli_bin, args.vault)
        if vault and not err:
            sub = "search:context" if args.context else "search"
            obs_args = [sub, f"query={args.query}"]
            if args.path:
                obs_args.append(f"path={args.path}")
            if args.limit:
                obs_args.append(f"limit={args.limit}")
            if args.json:
                obs_args.append("format=json")
            proc = run_obsidian(cli_bin, vault, obs_args)
            if proc.stdout:
                print(proc.stdout.rstrip())
            if proc.stderr:
                print(proc.stderr.rstrip(), file=sys.stderr)
            return _exit_code(proc)
        reason = err
    else:
        reason = "未找到 Obsidian CLI"

    if args.no_fallback:
        print(f"[ERROR] Obsidian CLI 不可用且已禁用降级：{reason}", file=sys.stderr)
        return 1

    print(f"[DEGRADED] Obsidian CLI 不可用（{reason}），降级为本地只读检索：", file=sys.stderr)
    return _fallback_search(args.query, args.path or "", args.limit, args.context)


def cmd_obsidian_passthrough(args: argparse.Namespace, obs_args: list[str], allow_local_read: str | None = None) -> int:
    cli_bin = find_obsidian_cli()
    if cli_bin:
        vault, err = resolve_vault(cli_bin, args.vault)
        if vault and not err:
            proc = run_obsidian(cli_bin, vault, obs_args)
            _print_proc(proc)
            return _exit_code(proc)
        reason = err
    else:
        reason = "未找到 Obsidian CLI"

    if allow_local_read:
        target = VAULT_ROOT / allow_local_read
        if target.exists():
            print(f"[DEGRADED] Obsidian CLI 不可用（{reason}），降级直接读取本地文件：", file=sys.stderr)
            print(target.read_text(encoding="utf-8"))
            return 0

    print(f"[ERROR] 该操作要求官方 Obsidian CLI 在线以保障图谱与双链一致性：{reason}", file=sys.stderr)
    return 1


def _local_note(rel_path: str) -> Path | None:
    """Note path under this repo's ``docs/``; None if it would escape the vault."""
    root = VAULT_ROOT.resolve()
    target = (root / rel_path).resolve()
    if not target.is_relative_to(root):
        return None
    return target if target.suffix == ".md" else target.with_name(target.name + ".md")


def _refuse_existing_note(rel_path: str, overwrite: bool) -> bool:
    """Stop ``create`` on an existing note unless --overwrite was given.

    Also guards the CLI path: rather than fail there, the CLI silently creates a
    ``<name> 1.md`` next to the existing note.
    """
    target = _local_note(rel_path)
    if overwrite or target is None or not target.exists():
        return False
    print(f'[ERROR] File "{rel_path}" already exists. Use --overwrite to replace it.', file=sys.stderr)
    return True


def _local_append(rel_path: str, content: str) -> int:
    """``append`` by hand, with the CLI's semantics: on a new line, ``\\n`` is a newline."""
    target = _local_note(rel_path)
    if target is None or not target.is_file():
        print(f'[ERROR] File "{rel_path}" not found.', file=sys.stderr)
        return 1
    with target.open("ab") as fh:
        fh.write(b"\n" + content.replace("\\n", "\n").encode("utf-8"))
    return 0


def _local_create(rel_path: str, content: str, *, overwrite: bool) -> int:
    target = _local_note(rel_path)
    if target is None:
        print(f"[ERROR] 路径超出知识库范围: {rel_path}", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode("utf-8"))
    return 0


# Obsidian CLI silently drops ``content=`` arguments once ``content=<payload>``
# reaches 4096 UTF-8 bytes while still exiting 0 (PIT-042).
CLI_ARG_MAX_BYTES = 4000


def cmd_write(
    args: argparse.Namespace,
    obs_args: list[str],
    local: Callable[[], int],
    *,
    rel_path: str | None = None,
) -> int:
    """Vault write via the CLI, else by hand in this repo's ``docs/``.

    ``append`` and ``create`` cannot break ``[[wikilinks]]``, so unlike ``move`` /
    ``rename`` they stay available when the CLI is offline, cannot address this
    worktree's vault, or would exceed the CLI's 4 KiB argument ceiling (PIT-042).
    """
    if any(len(arg.encode("utf-8")) > CLI_ARG_MAX_BYTES for arg in obs_args):
        return local()
    cli_bin = find_obsidian_cli()
    vault, err = resolve_vault(cli_bin, args.vault) if cli_bin else (None, "未找到 Obsidian CLI")
    if vault and not err:
        target = _local_note(rel_path) if rel_path else None
        before = target.read_bytes() if (target and target.is_file()) else None
        proc = run_obsidian(cli_bin, vault, obs_args)
        after = target.read_bytes() if (target and target.is_file()) else None
        if (
            proc.returncode == 0
            and target is not None
            and not proc.stdout.strip()
            and not proc.stderr.strip()
            and after == before
        ):
            print("[WARN] Obsidian CLI 返回 0 但未落盘，自动改用本地直接写入。", file=sys.stderr)
            return local()
        _print_proc(proc)
        return _exit_code(proc)
    print(f"[DEGRADED] Obsidian CLI 不可用（{err}），降级为直接写当前仓库的文件：", file=sys.stderr)
    return local()


def cmd_lint(args: argparse.Namespace) -> int:
    cli_bin = find_obsidian_cli()
    vault, err = (resolve_vault(cli_bin, args.vault) if cli_bin else (None, "未找到 Obsidian CLI"))

    errors, warnings, stats = _local_lint_checks()
    print("=== OpenWebHarness KB Lint ===")
    print(
        f"Wiki 笔记总数: {stats['wiki_total']} (其中 pitfalls: {stats['pitfalls_total']}) | "
        f"index.md 行数: {stats['index_lines']}/{INDEX_MAX_LINES} | "
        f"待实测标注数: {stats['pending_markers']} | "
        f"冷启动三文件: {stats['cold_start_chars']}/{COLD_START_MAX_CHARS} 字符"
    )

    if cli_bin and vault and not err:
        print(f"Engine: Official Obsidian CLI (vault={vault})")
        for title, sub_args in (
            ("Unresolved Links", ["unresolved", "verbose"]),
            ("Orphans", ["orphans"]),
            ("Deadends", ["deadends"]),
        ):
            proc = run_obsidian(cli_bin, vault, sub_args)
            out = proc.stdout.strip()
            print(f"\n--- Obsidian {title} ---")
            print(out if out else "(none)")
    else:
        print(f"Engine: [DEGRADED] Local regex fallback ({err})")
        unresolved, orphans = _degraded_link_checks()
        print(f"\n--- Unresolved Links (local): {len(unresolved)} ---")
        for item in unresolved:
            print(f"  - {item}")
        if unresolved:
            errors.append(f"存在 {len(unresolved)} 处断链")
        print(f"\n--- Orphan Wiki Notes (local): {len(orphans)} ---")
        for item in orphans:
            print(f"  - {item}")

    print(f"\n--- Structural Errors: {len(errors)} ---")
    for e in errors:
        print(f"  [ERR] {e}")
    print(f"--- Structural Warnings: {len(warnings)} ---")
    for w in warnings:
        print(f"  [WARN] {w}")

    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="OpenWebHarness Knowledge Base CLI (Obsidian CLI first)")
    p.add_argument("--vault", help="显式指定 Obsidian 仓库：登记 id 或名称（默认按当前工作树的 docs/ 路径自动匹配，或读取 OBSIDIAN_VAULT）")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="检查 Obsidian CLI 连接与 Vault 映射状态")

    sp_search = sub.add_parser("search", help="按 Obsidian 索引检索（支持 path:/tag:/[prop:val]）")
    sp_search.add_argument("query", help="Obsidian 搜索表达式或关键词")
    sp_search.add_argument("--path", default="wiki", help="限定子目录（默认 wiki）")
    sp_search.add_argument("--limit", type=int, default=10, help="最多返回条数（默认 10）")
    sp_search.add_argument("--context", action="store_true", help="输出命中行上下文 (search:context)")
    sp_search.add_argument("--json", action="store_true", help="输出 JSON 格式")
    sp_search.add_argument("--no-fallback", action="store_true", help="禁用无 CLI 时的 rg 降级")

    sp_read = sub.add_parser("read", help="读取指定笔记（vault 相对路径）")
    sp_read.add_argument("path", help="例如 wiki/contracts/DSH协议与代理契约.md")

    sp_bl = sub.add_parser("backlinks", help="查询某篇笔记的所有反向引用（改契约前查影响面）")
    sp_bl.add_argument("path", help="例如 wiki/contracts/DSH协议与代理契约.md")
    sp_bl.add_argument("--counts", action="store_true")
    sp_bl.add_argument("--json", action="store_true")

    sp_links = sub.add_parser("links", help="查询某篇笔记的所有出链")
    sp_links.add_argument("path")

    sp_tags = sub.add_parser("tags", help="列出全库标签及频次")
    sp_tags.add_argument("--counts", action="store_true")

    sp_props = sub.add_parser("properties", help="查看笔记 Frontmatter 属性")
    sp_props.add_argument("path")

    sp_pset = sub.add_parser("prop-set", help="设置笔记 Frontmatter 单字段属性")
    sp_pset.add_argument("path")
    sp_pset.add_argument("name")
    sp_pset.add_argument("value")

    sp_create = sub.add_parser("create", help="新建笔记（CLI 不可用时直接写入当前仓库的 docs/）")
    sp_create.add_argument("path", help="例如 wiki/pitfalls/PIT-002-xxx.md")
    sp_create.add_argument("--content", help="正文内容")
    sp_create.add_argument("--from-file", help="从本地临时文件读取正文内容")
    sp_create.add_argument("--overwrite", action="store_true")

    sp_append = sub.add_parser("append", help="向指定笔记末尾追加内容（如 log.md；CLI 不可用时直接写入当前仓库的 docs/）")
    sp_append.add_argument("path")
    sp_append.add_argument("content")

    sp_move = sub.add_parser("move", help="安全移动笔记并自动更新全库 [[双链]]（强制要求 Obsidian CLI 在线）")
    sp_move.add_argument("path")
    sp_move.add_argument("to")

    sp_rename = sub.add_parser("rename", help="安全重命名笔记并自动更新全库 [[双链]]（强制要求 Obsidian CLI 在线）")
    sp_rename.add_argument("path")
    sp_rename.add_argument("name")

    sub.add_parser("lint", help="执行全库图谱与结构体检（断链/孤立页/死胡同/Frontmatter/L0 行数预算）")

    sub.add_parser(
        "sync",
        help="按坑笔记的 Frontmatter 重新生成地图坑表与各开发卡的“动手前必读的坑”（不依赖 Obsidian CLI）",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "status":
        return cmd_status(args)
    if args.command == "search":
        return cmd_search(args)
    if args.command == "read":
        return cmd_obsidian_passthrough(args, ["read", f"path={args.path}"], allow_local_read=args.path)
    if args.command == "backlinks":
        oargs = ["backlinks", f"path={args.path}"]
        if args.counts:
            oargs.append("counts")
        if args.json:
            oargs.append("format=json")
        return cmd_obsidian_passthrough(args, oargs)
    if args.command == "links":
        return cmd_obsidian_passthrough(args, ["links", f"path={args.path}"])
    if args.command == "tags":
        oargs = ["tags", "counts"] if args.counts else ["tags"]
        return cmd_obsidian_passthrough(args, oargs)
    if args.command == "properties":
        return cmd_obsidian_passthrough(args, ["properties", f"path={args.path}"])
    if args.command == "prop-set":
        return cmd_obsidian_passthrough(
            args, ["property:set", f"path={args.path}", f"name={args.name}", f"value={args.value}"]
        )
    if args.command == "create":
        if _refuse_existing_note(args.path, args.overwrite):
            return 1
        content = args.content or ""
        if args.from_file:
            content = Path(args.from_file).read_text(encoding="utf-8")
        oargs = ["create", f"path={args.path}", f"content={content}"]
        if args.overwrite:
            oargs.append("overwrite")
        # Inline content follows the CLI's `\n` convention; a file is taken as-is.
        local_content = content if args.from_file else content.replace("\\n", "\n")
        return cmd_write(
            args,
            oargs,
            lambda: _local_create(args.path, local_content, overwrite=args.overwrite),
            rel_path=args.path,
        )
    if args.command == "append":
        content = args.content
        return cmd_write(
            args,
            ["append", f"path={args.path}", f"content={content}"],
            lambda: _local_append(args.path, content),
            rel_path=args.path,
        )
    if args.command == "move":
        return cmd_obsidian_passthrough(args, ["move", f"path={args.path}", f"to={args.to}"])
    if args.command == "rename":
        return cmd_obsidian_passthrough(args, ["rename", f"path={args.path}", f"name={args.name}"])
    if args.command == "lint":
        return cmd_lint(args)
    if args.command == "sync":
        return cmd_sync(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
