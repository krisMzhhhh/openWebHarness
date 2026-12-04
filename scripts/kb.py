#!/usr/bin/env python3
"""OpenWebHarness Knowledge Base CLI wrapper (Obsidian CLI first, rg/local fallback).

Designed to scale cleanly from dozens to thousands of docs/wiki/ and docs/wiki/pitfalls/ notes:
- Primary engine: Official Obsidian CLI (Obsidian v1.12+, e.g. `obsidian` or Windows `Obsidian.com`)
  leveraging Obsidian's live inverted index, metadata properties, graph queries (`backlinks`,
  `links`, `orphans`, `unresolved`, `deadends`), and link-preserving `move`/`rename`.
- Safe degraded fallback: For read-only `search` and `lint` in headless Linux/CI or when Obsidian
  Desktop is closed, gracefully degrades to `rg`/local scanning while REFUSING destructive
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
from typing import Sequence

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


def resolve_vault(cli_bin: str, explicit_vault: str | None) -> tuple[str | None, str | None]:
    """Return (vault_name, error_message).

    Checks --vault / OBSIDIAN_VAULT first, then probes `obsidian vaults verbose` to match
    the vault pointing to `<repo>/docs`.
    """
    env_vault = explicit_vault or os.environ.get("OBSIDIAN_VAULT")
    probe = _run_raw([cli_bin, "vaults", "verbose"])
    err = _is_cli_unavailable(probe)
    if err:
        return None, err

    target_norm = os.path.normcase(os.path.normpath(str(VAULT_ROOT.resolve())))
    lines = [ln.strip() for ln in probe.stdout.splitlines() if ln.strip()]

    if env_vault:
        return env_vault, None

    # Match exact registered path for `<repo>/docs` (handles both tab-separated and multi-space output).
    for ln in lines:
        parts = re.split(r"\t+|\s{2,}", ln, maxsplit=1)
        if len(parts) == 2:
            v_name, v_path = parts[0].strip(), parts[1].strip()
            if os.path.normcase(os.path.normpath(v_path)) == target_norm:
                return v_name, None
        # Fallback substring check in case format is `name (path)` or similar
        if target_norm in os.path.normcase(os.path.normpath(ln)):
            token = ln.split("\t")[0].split("  ")[0].strip()
            if token:
                return token, None

    # Check if a vault literally named `openWebHarness` or `docs` exists
    names = [re.split(r"\t+|\s{2,}", ln, maxsplit=1)[0].strip() for ln in lines]
    for candidate in ("openWebHarness", "docs"):
        if candidate in names:
            return candidate, None

    return (
        None,
        f"Obsidian CLI 已连接，但未在已注册仓库中找到 `{VAULT_ROOT}`。\n"
        f"请在 Obsidian 中选择「打开本地仓库」并指向 `{VAULT_ROOT}`，"
        f"或设置环境变量 OBSIDIAN_VAULT=<你的仓库名>。\n"
        f"当前已注册仓库输出：\n{probe.stdout.strip() or '(空)'}",
    )


def run_obsidian(
    cli_bin: str,
    vault: str,
    args: Sequence[str],
) -> subprocess.CompletedProcess[str]:
    cmd = [cli_bin, f"vault={vault}", *args]
    return _run_raw(cmd)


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
        print(
            "Fix Hint   : 1) 打开 Obsidian -> Settings -> General -> Advanced -> 开启 Command line interface 并点击 Register CLI;\n"
            "             2) 在 Obsidian 中以本地仓库打开本项目的 `docs/` 目录。"
        )
        return 1
    print(f"Vault Name : {vault}")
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
            if proc.stdout:
                print(proc.stdout.rstrip())
            if proc.stderr:
                print(proc.stderr.rstrip(), file=sys.stderr)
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

    sp_create = sub.add_parser("create", help="通过 Obsidian CLI 新建笔记")
    sp_create.add_argument("path", help="例如 wiki/pitfalls/PIT-002-xxx.md")
    sp_create.add_argument("--content", help="正文内容")
    sp_create.add_argument("--from-file", help="从本地临时文件读取正文内容")
    sp_create.add_argument("--overwrite", action="store_true")

    sp_append = sub.add_parser("append", help="向指定笔记末尾追加内容（如 log.md）")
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
        content = args.content or ""
        if args.from_file:
            content = Path(args.from_file).read_text(encoding="utf-8")
        oargs = ["create", f"path={args.path}", f"content={content}"]
        if args.overwrite:
            oargs.append("overwrite")
        return cmd_obsidian_passthrough(args, oargs)
    if args.command == "append":
        return cmd_obsidian_passthrough(args, ["append", f"path={args.path}", f"content={args.content}"])
    if args.command == "move":
        return cmd_obsidian_passthrough(args, ["move", f"path={args.path}", f"to={args.to}"])
    if args.command == "rename":
        return cmd_obsidian_passthrough(args, ["rename", f"path={args.path}", f"name={args.name}"])
    if args.command == "lint":
        return cmd_lint(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
