#!/usr/bin/env python3
"""OpenWebHarness Knowledge Base CLI wrapper (Obsidian CLI first, rg/local fallback).

Designed to scale cleanly from dozens to thousands of docs/wiki/ and docs/wiki/pitfalls/ notes:
- Primary engine: Official Obsidian CLI (Obsidian v1.12+, e.g. `obsidian` or Windows `Obsidian.com`)
  leveraging Obsidian's live inverted index, metadata properties, graph queries (`backlinks`,
  `links`, `orphans`, `unresolved`, `deadends`), and link-preserving `move`/`rename`.
- Safe degraded fallback: For read-only `search` and `lint` (plus link-neutral `append`/`create`) in
  headless Linux/CI, when Obsidian Desktop is closed, or when the CLI's `vault=<name>` resolves to
  another git worktree's vault, gracefully degrades to local files while REFUSING destructive
  `move`/`rename` operations that would break [[wikilinks]].
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
VAULT_ROOT = REPO_ROOT / "docs"
WIKI_ROOT = VAULT_ROOT / "wiki"
INDEX_FILE = VAULT_ROOT / "index.md"
INDEX_MAX_LINES = 100

REQUIRED_WIKI_KEYS = ("type", "layer", "status", "sources", "tags", "code_paths", "updated")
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


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(path))


def _parse_vaults(output: str) -> list[tuple[str, str]]:
    """``(name, path)`` per line of ``vaults verbose``; ``path`` is '' if absent."""
    entries: list[tuple[str, str]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = re.split(r"\t+|\s{2,}", line.strip(), maxsplit=1)
        entries.append((parts[0].strip(), parts[1].strip() if len(parts) == 2 else ""))
    return entries


def _cli_vault_path(cli_bin: str, vault: str) -> str | None:
    """Folder the CLI's ``vault=<name>`` really resolves to, or None if unknown."""
    proc = _run_raw([cli_bin, f"vault={vault}", "vault"])
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        key, _, value = line.partition("\t")
        if key.strip() == "path" and value.strip():
            return value.strip()
    return None


def resolve_vault(cli_bin: str, explicit_vault: str | None) -> tuple[str | None, str | None]:
    """Return (vault_name, error_message).

    Checks --vault / OBSIDIAN_VAULT first, then probes `obsidian vaults verbose` to match
    the vault pointing at `<repo>/docs`. Vault names are not unique — every git worktree
    of this repo registers a `docs` vault — so when the name is shared, `vault=<name>` must
    be confirmed to land on this repo before anything relies on it. Only an explicit
    ``--vault`` overrides that check (with a warning).
    """
    env_vault = explicit_vault or os.environ.get("OBSIDIAN_VAULT")
    probe = _run_raw([cli_bin, "vaults", "verbose"])
    err = _is_cli_unavailable(probe)
    if err:
        return None, err

    target = _norm(VAULT_ROOT.resolve())
    entries = _parse_vaults(probe.stdout)
    names = [name for name, _ in entries]
    vault: str | None = env_vault

    # Match exact registered path for `<repo>/docs` (handles both tab-separated and multi-space output).
    if vault is None:
        vault = next((name for name, path in entries if path and _norm(path) == target), None)
    if vault is None:
        # Fallback substring check in case format is `name (path)` or similar
        for line in probe.stdout.splitlines():
            if target in _norm(line):
                token = re.split(r"\t+|\s{2,}", line, maxsplit=1)[0].strip()
                if token:
                    vault = token
                    break
    # Check if a vault literally named `openWebHarness` or `docs` exists
    if vault is None:
        vault = next((candidate for candidate in ("openWebHarness", "docs") if candidate in names), None)
    if vault is None:
        return (
            None,
            f"Obsidian CLI 已连接，但未在已注册仓库中找到 `{VAULT_ROOT}`。\n"
            f"请在 Obsidian 中选择「打开本地仓库」并指向 `{VAULT_ROOT}`，"
            f"或设置环境变量 OBSIDIAN_VAULT=<你的仓库名>。\n"
            f"当前已注册仓库输出：\n{probe.stdout.strip() or '(空)'}",
        )

    if sum(1 for name in names if name.lower() == vault.lower()) > 1:
        actual = _cli_vault_path(cli_bin, vault)
        if actual is None or _norm(actual) != target:
            if explicit_vault:
                print(
                    f"[WARN] `--vault {vault}` 指向 {actual or '未知路径'}，而不是当前仓库的 {VAULT_ROOT}",
                    file=sys.stderr,
                )
            elif actual is None:
                return None, (
                    f"{VAULT_MISMATCH}：存在多个名为 `{vault}` 的仓库，且无法确认 CLI 的 `vault={vault}` "
                    f"指向哪一个（当前仓库为 `{VAULT_ROOT}`）；请只保留一个同名仓库"
                )
            else:
                return None, (
                    f"{VAULT_MISMATCH}：CLI 的 `vault={vault}` 实际指向 `{actual}`，而不是当前仓库的 "
                    f"`{VAULT_ROOT}`（通常是同一仓库的多个 git worktree）；请只保留一个名为 `{vault}` "
                    f"的仓库，或改在 CLI 指向的那个工作树中执行"
                )
    return vault, None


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


def _local_lint_checks() -> tuple[list[str], list[str], dict[str, int]]:
    """Run structural checks that Obsidian CLI alone does not cover (frontmatter, L0 cap, [待实测])."""
    errors: list[str] = []
    warnings: list[str] = []

    wiki_files = sorted(WIKI_ROOT.rglob("*.md")) if WIKI_ROOT.exists() else []
    stats = {
        "wiki_total": len(wiki_files),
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
                "（请勿将海量 pitfalls/ 细粒度笔记逐条堆入 index.md）"
            )
    else:
        index_text = ""
        errors.append("缺少 docs/index.md")

    core_categories = {"contracts", "decisions", "layers"}
    for md in wiki_files:
        rel = md.relative_to(VAULT_ROOT).as_posix()
        text = md.read_text(encoding="utf-8")
        fm = _parse_frontmatter(text)
        missing = [k for k in REQUIRED_WIKI_KEYS if k not in fm]
        if missing:
            errors.append(f"{rel}: 缺少必填 Frontmatter 字段 {missing}")

        if "pitfalls" in md.parts:
            stats["pitfalls_total"] += 1
            if "error_sig" not in fm:
                warnings.append(f"{rel}: 建议补充 `error_sig` 字段以便千篇级踩坑库精准召回")

        stats["pending_markers"] += text.count("[待实测]")

        # Core skeleton notes should be reachable from L0 index.md
        cat = md.parent.name
        if cat in core_categories and f"[[{md.stem}]]" not in index_text:
            warnings.append(f"{rel}: 核心骨架笔记未在 docs/index.md 登记 `[[{md.stem}]]`")

        # Validate code_paths format (report only if repo already has code directories)
        if (REPO_ROOT / "gateway").exists() and fm.get("code_paths"):
            for cp in fm["code_paths"].splitlines():
                cp_clean = cp.strip().strip("'\"")
                if cp_clean and not any(ch in cp_clean for ch in "*{}"):
                    if not (REPO_ROOT / cp_clean).exists():
                        warnings.append(f"{rel}: code_paths 指向路径尚不存在 `{cp_clean}`")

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
        if err.startswith(VAULT_MISMATCH):
            print(
                "Fix Hint   : Obsidian CLI 只能按仓库名寻址，而同一仓库的每个 git worktree 都有一个同名的 `docs/`，无法区分。\n"
                "             请在 Obsidian 中关闭其他同名仓库，只保留当前工作树的 `docs/`；在此之前 kb.py 只按路径读写当前工作树。"
            )
        else:
            print(
                "Fix Hint   : 1) 打开 Obsidian -> Settings -> General -> Advanced -> 开启 Command line interface 并点击 Register CLI;\n"
                "             2) 在 Obsidian 中以本地仓库打开本项目的 `docs/` 目录。"
            )
        return 1
    print(f"Vault Name : {vault}")
    print(f"CLI Target : {_cli_vault_path(cli_bin, vault) or '(unknown)'}")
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
            return proc.returncode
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
            return proc.returncode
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


def cmd_write(args: argparse.Namespace, obs_args: list[str], local: Callable[[], int]) -> int:
    """Vault write via the CLI, else by hand in this repo's ``docs/``.

    ``append`` and ``create`` cannot break ``[[wikilinks]]``, so unlike ``move`` /
    ``rename`` they stay available when the CLI is offline — or resolves
    ``vault=<name>`` to another worktree's vault.
    """
    cli_bin = find_obsidian_cli()
    vault, err = resolve_vault(cli_bin, args.vault) if cli_bin else (None, "未找到 Obsidian CLI")
    if vault and not err:
        proc = run_obsidian(cli_bin, vault, obs_args)
        _print_proc(proc)
        return proc.returncode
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
        f"待实测标注数: {stats['pending_markers']}"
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
    p.add_argument("--vault", help="显式指定 Obsidian Vault 名称（默认自动匹配 docs/ 或读取 OBSIDIAN_VAULT）")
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
            args, oargs, lambda: _local_create(args.path, local_content, overwrite=args.overwrite)
        )
    if args.command == "append":
        content = args.content
        return cmd_write(
            args,
            ["append", f"path={args.path}", f"content={content}"],
            lambda: _local_append(args.path, content),
        )
    if args.command == "move":
        return cmd_obsidian_passthrough(args, ["move", f"path={args.path}", f"to={args.to}"])
    if args.command == "rename":
        return cmd_obsidian_passthrough(args, ["rename", f"path={args.path}", f"name={args.name}"])
    if args.command == "lint":
        return cmd_lint(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
