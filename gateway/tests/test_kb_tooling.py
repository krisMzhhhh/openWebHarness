"""Knowledge-base tooling: what ``scripts/kb.py sync`` renders and ``lint`` checks.

The pit table on the map and every development card's “动手前必读的坑” list are
generated from pit Frontmatter. These tests build a small vault from scratch, so
they do not move when the real ``docs/`` does; the last one checks the real one.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import shutil
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parents[2]


def _load_kb():  # scripts/ is outside every package, so load the file by path
    spec = importlib.util.spec_from_file_location("kb", REPO_DIR / "scripts" / "kb.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


kb = _load_kb()

INDEX = "docs/index.md"
PITS = "docs/wiki/pitfalls"
CARDS = "docs/wiki/layers"
STALE = "与坑笔记的 `severity` / `affects` 对不上，运行 `python scripts/kb.py sync`"


def _frontmatter(fields: dict[str, str]) -> str:
    lines = ["---"]
    for name, value in fields.items():
        lines += [f"{name}:", "  - docs/index.md"] if name == "sources" else [f"{name}: {value}"]
    return "\n".join([*lines, "code_paths:", "updated: 2026-12-06", "---", ""]) + "\n"


def _pit(number: int, stem: str, severity: str, affects: str, *, status: str = "active") -> str:
    fields = {"type": "pitfall", "layer": "04-runtime", "status": status}
    if status == "active":
        fields |= {"severity": severity, "affects": f"[{affects}]", "error_sig": "[sig]"}
    fields |= {"sources": "", "tags": "pitfall, batch-index" if status == "superseded" else "pitfall"}
    return _frontmatter(fields) + f"\n# PIT-{number}：{stem}\n\n正文。\n"


def _card(stem: str, layers: str | None) -> str:
    block = "" if layers is None else f'<!-- kb:pits:start layers="{layers}" -->\n{kb.PITS_END}\n'
    fields = {"type": "layer", "layer": "04-runtime", "status": "active", "sources": "", "tags": "layer"}
    return _frontmatter(fields) + f"\n# {stem}\n\n## 动手前必读的坑\n" + block


def _build_vault(root: Path) -> None:
    (root / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8", newline="\n")
    (root / PITS).mkdir(parents=True)
    (root / CARDS).mkdir()
    (root / "docs/status.md").write_text("# status\n", encoding="utf-8", newline="\n")
    (root / INDEX).write_text(
        "# map\n\n## 开发卡\n"
        "- [[01-02-card]]\n- [[03-card]]\n- [[00-card]]\n- [[99-card]]\n\n"
        "## 踩坑记录\n"
        f"{kb.PIT_TABLE_START}\n{kb.PIT_TABLE_END}\n",
        encoding="utf-8",
        newline="\n",
    )
    notes = {
        f"{PITS}/PIT-001-名字自带高危坑.md": _pit(1, "名字自带高危坑", "high", "01-base, 03-presets"),
        f"{PITS}/PIT-002-中危坑.md": _pit(2, "中危坑", "medium", "02-auth, 03-presets"),
        f"{PITS}/PIT-003-低危坑.md": _pit(3, "低危坑", "low", "01-base"),
        f"{PITS}/PIT-004-批次索引.md": _pit(4, "批次索引", "high", "01-base", status="superseded"),
        f"{PITS}/PIT-005-高危坑.md": _pit(5, "高危坑", "high", "01-base, 02-auth, 03-presets"),
        f"{CARDS}/01-02-card.md": _card("01-02-card", "01-base 02-auth"),
        f"{CARDS}/03-card.md": _card("03-card", "03-presets"),
        # A pre-check list and a roadmap carry no must-read list of their own.
        f"{CARDS}/00-card.md": _card("00-card", None),
        f"{CARDS}/99-card.md": _card("99-card", None),
    }
    for rel, text in notes.items():
        (root / rel).write_text(text, encoding="utf-8", newline="\n")


def _point_kb_at(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    docs = root / "docs"
    monkeypatch.setattr(kb, "REPO_ROOT", root)
    monkeypatch.setattr(kb, "VAULT_ROOT", docs)
    monkeypatch.setattr(kb, "WIKI_ROOT", docs / "wiki")
    monkeypatch.setattr(kb, "INDEX_FILE", docs / "index.md")
    monkeypatch.setattr(kb, "PIT_CATEGORY_PAGE", root / PITS / "索引-踩坑.md")
    monkeypatch.setattr(kb, "COLD_START_FILES", (root / "AGENTS.md", docs / "status.md", docs / "index.md"))


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _build_vault(tmp_path)
    _point_kb_at(monkeypatch, tmp_path)
    return tmp_path


def _read(root: Path, rel: str) -> str:
    return (root / rel).read_text(encoding="utf-8")


def _replace(root: Path, rel: str, old: str, new: str) -> None:
    path = root / rel
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"{rel}: expected exactly one {old!r}"
    path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")


def _block(text: str, start_prefix: str, end: str) -> list[str]:
    """The lines between the first line starting with ``start_prefix`` and the ``end`` line."""
    lines = text.split("\n")
    return lines[next(i for i, line in enumerate(lines) if line.startswith(start_prefix)) + 1 : lines.index(end)]


def _card_lines(root: Path, card: str) -> list[str]:
    return _block(_read(root, f"{CARDS}/{card}.md"), "<!-- kb:pits:start", kb.PITS_END)


def _lint() -> tuple[list[str], list[str], dict[str, int]]:
    return kb._local_lint_checks()


def _stale(warnings: list[str], what: str) -> list[str]:
    """Warnings that name ``what`` (坑表 or 必读的坑) as out of date, without the fixed tail."""
    return [warning.split(what)[0] for warning in warnings if f"{what}{STALE}" in warning]


def _sync() -> str:
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        assert kb.cmd_sync(None) == 0
    return stdout.getvalue()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


# --- sync --------------------------------------------------------------------


def test_sync_fills_the_table_and_the_cards_from_frontmatter(vault: Path) -> None:
    _sync()
    # Most severe first, then by number: PIT-005 outranks the lower-numbered PIT-002.
    assert _block(_read(vault, INDEX), kb.PIT_TABLE_START, kb.PIT_TABLE_END) == [
        "| 坑 | 严重度 | 影响层 |",
        "| :--- | :---: | :--- |",
        "| [[PIT-001-名字自带高危坑]] | 高 | 01、03 |",
        "| [[PIT-005-高危坑]] | 高 | 01~03 |",
        "| [[PIT-002-中危坑]] | 中 | 02、03 |",
        "| [[PIT-003-低危坑]] | 低 | 01 |",
        "",
        "已取代（只留作旧链接的跳转）：[[PIT-004-批次索引]]",
    ]
    assert _card_lines(vault, "01-02-card") == [
        "- [[PIT-001-名字自带高危坑]] — 名字自带高危坑",
        "- [[PIT-005-高危坑]] — 高危坑",
        "- [[PIT-002-中危坑]] — 中危坑",
        "- [[PIT-003-低危坑]] — 低危坑",
    ]
    assert _card_lines(vault, "03-card") == [
        "- [[PIT-001-名字自带高危坑]] — 名字自带高危坑",
        "- [[PIT-005-高危坑]] — 高危坑",
        "- [[PIT-002-中危坑]] — 中危坑",
    ]
    errors, warnings, stats = _lint()
    assert (errors, warnings) == ([], [])
    # Four live pits, the batch page among the seven notes, the cards included.
    assert (stats["pitfalls_total"], stats["wiki_total"]) == (4, 9)


def test_sync_changes_nothing_when_run_twice(vault: Path) -> None:
    _sync()
    before = _snapshot(vault)
    assert "已是最新" in _sync()
    assert _snapshot(vault) == before


# --- lint: a block left stale ------------------------------------------------


def test_lint_catches_a_severity_change_that_the_file_name_would_have_masked(vault: Path) -> None:
    # An earlier check looked for the label anywhere in the row, and “高” is in this file name.
    _sync()
    _replace(vault, f"{PITS}/PIT-001-名字自带高危坑.md", "severity: high", "severity: medium")
    errors, warnings, _ = _lint()
    assert errors == []
    assert _stale(warnings, "坑表") == [INDEX + ": "]
    # Demoting PIT-001 below PIT-005 reorders both cards that list it.
    assert _stale(warnings, "“动手前必读的坑”清单") == [f"{CARDS}/01-02-card.md: ", f"{CARDS}/03-card.md: "]
    assert len(warnings) == 3

    assert "index.md" in _sync()
    assert _lint()[1] == []
    assert "| [[PIT-001-名字自带高危坑]] | 中 | 01、03 |" in _read(vault, INDEX)


def test_lint_catches_an_affects_change_and_sync_repairs_it(vault: Path) -> None:
    _sync()
    _replace(vault, f"{PITS}/PIT-003-低危坑.md", "affects: [01-base]", "affects: [01-base, 03-presets]")
    errors, warnings, _ = _lint()
    assert not errors
    # Only the card that gains a line is stale; the other one lists PIT-003 already.
    assert _stale(warnings, "“动手前必读的坑”清单") == [f"{CARDS}/03-card.md: "]
    assert len(_stale(warnings, "坑表")) == 1

    changed = _sync()
    assert "03-card.md" in changed and "index.md" in changed and "01-02-card.md" not in changed
    assert "- [[PIT-003-低危坑]] — 低危坑" in _card_lines(vault, "03-card")
    assert _lint()[1] == []


# --- category index page -----------------------------------------------------


def test_hand_made_category_page_is_a_map_page_not_a_note(vault: Path) -> None:
    page = vault / f"{PITS}/索引-手工.md"
    page.write_text("# 踩坑\n\n- [[PIT-001-名字自带高危坑]]\n", encoding="utf-8", newline="\n")
    errors, warnings, stats = _lint()
    assert errors == []  # no Frontmatter, no pit fields demanded
    assert (stats["pitfalls_total"], stats["wiki_total"]) == (4, 9)  # the page is not counted
    assert any("类索引页未在地图登记" in warning for warning in warnings)

    _sync()
    assert "| [[PIT-005-高危坑]] | 高 | 01~03 |" in _read(vault, f"{PITS}/索引-手工.md")  # block appended
    assert _block(_read(vault, INDEX), kb.PIT_TABLE_START, kb.PIT_TABLE_END) == [
        "- [[索引-手工]]：全部坑笔记的坑表（4 篇）"
    ]
    assert _lint()[1] == []


def test_sync_moves_the_table_to_a_category_page_once_pits_pass_the_cap(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kb, "CATEGORY_INDEX_MAX", 4)
    _sync()
    assert not (vault / f"{PITS}/索引-踩坑.md").exists()

    (vault / f"{PITS}/PIT-006-新坑.md").write_text(
        _pit(6, "新坑", "medium", "01-base"), encoding="utf-8", newline="\n"
    )
    errors, warnings, _ = _lint()
    assert not errors
    assert any("超过 4 篇" in warning for warning in warnings)
    assert any("未在地图登记 `[[PIT-006-新坑]]`" in warning for warning in warnings)

    assert "索引-踩坑.md（新建）" in _sync()
    page = _read(vault, f"{PITS}/索引-踩坑.md")
    assert page.startswith("---\ntype: index\nupdated: ") and "| [[PIT-006-新坑]] | 中 | 01 |" in page
    assert _block(_read(vault, INDEX), kb.PIT_TABLE_START, kb.PIT_TABLE_END) == [
        "- [[索引-踩坑]]：全部坑笔记的坑表（5 篇）"
    ]
    errors, warnings, stats = _lint()
    assert (errors, warnings) == ([], [])
    assert (stats["pitfalls_total"], stats["wiki_total"]) == (5, 10)  # the page is not counted

    # A stale table is still caught after it has moved off the map.
    _replace(vault, f"{PITS}/PIT-006-新坑.md", "severity: medium", "severity: high")
    assert _stale(_lint()[1], "坑表") == [f"{PITS}/索引-踩坑.md: "]
    _sync()

    # …and the page stays put when the count falls back below the cap.
    (vault / f"{PITS}/PIT-006-新坑.md").unlink()
    _sync()
    assert "全部坑笔记的坑表（4 篇）" in _read(vault, INDEX)
    assert (vault / f"{PITS}/索引-踩坑.md").exists()
    assert _lint()[1] == []


# --- superseded notes --------------------------------------------------------


def test_superseded_pit_leaves_the_table_and_the_counts_but_keeps_its_old_links(vault: Path) -> None:
    _sync()
    _replace(vault, f"{PITS}/PIT-003-低危坑.md", "status: active", "status: superseded")
    errors, warnings, _ = _lint()
    assert errors == [] and not any("缺少" in warning for warning in warnings)  # no pit fields demanded

    _sync()
    table = _read(vault, INDEX)
    assert "| [[PIT-003-低危坑]]" not in table
    assert "[[PIT-003-低危坑]]" in table.split("已取代")[1]  # still on the map for old links
    assert "[[PIT-003-低危坑]]" not in _card_lines(vault, "01-02-card")
    assert _lint()[2]["pitfalls_total"] == 3


# --- markers -----------------------------------------------------------------


def test_lint_reports_only_development_cards_that_lack_a_block(vault: Path) -> None:
    _sync()
    (vault / f"{CARDS}/09-card.md").write_text(
        _card("09-card", None), encoding="utf-8", newline="\n"
    )
    _replace(vault, INDEX, "- [[99-card]]\n", "- [[99-card]]\n- [[09-card]]\n")
    errors, warnings, _ = _lint()
    assert errors == []
    # 00 (pre-check) and 99 (roadmap) need none; 09 is a development layer.
    assert warnings == [
        f"{CARDS}/09-card.md: 开发卡缺少 `kb:pits` 标记块"
        "（照其他开发卡的“动手前必读的坑”补上，再运行 `python scripts/kb.py sync`）"
    ]


def test_sync_refuses_to_continue_when_the_map_has_no_table_marker(vault: Path) -> None:
    path = vault / INDEX
    path.write_text(
        _read(vault, INDEX).replace(f"{kb.PIT_TABLE_START}\n{kb.PIT_TABLE_END}\n", ""),
        encoding="utf-8",
        newline="\n",
    )
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        assert kb.cmd_sync(None) == 1
    assert "缺少" in stderr.getvalue()


def test_sync_keeps_crlf_line_endings(vault: Path) -> None:
    card = vault / f"{CARDS}/03-card.md"
    card.write_bytes(card.read_bytes().replace(b"\n", b"\r\n"))
    _sync()
    raw = card.read_bytes()
    assert raw.count(b"\n") == raw.count(b"\r\n") > 10
    assert b"- [[PIT-001-" in raw and b"- [[PIT-002-" in raw  # the list really was written


# --- what lint refuses to leave to faith -------------------------------------


def test_lint_refuses_an_affects_value_that_no_card_declares(vault: Path) -> None:
    # A mistyped layer id would otherwise drop the pit from that card's list in silence.
    _sync()
    _replace(vault, f"{PITS}/PIT-002-中危坑.md", "affects: [02-auth, 03-presets]", "affects: [02-auth, 3-presets]")
    _sync()
    errors, warnings, _ = _lint()
    assert errors == []
    assert warnings == [
        "wiki/pitfalls/PIT-002-中危坑.md: `affects` 里的 ['3-presets'] 不是任何开发卡声明的层 id，这些层将看不到这篇"
    ]
    assert not any("[[PIT-002-中危坑]]" in line for line in _card_lines(vault, "03-card"))


def test_lint_refuses_a_severity_outside_the_three_levels(vault: Path) -> None:
    _sync()
    _replace(vault, f"{PITS}/PIT-001-名字自带高危坑.md", "severity: high", "severity: hight")
    _sync()
    assert _lint()[:2] == ([], ["wiki/pitfalls/PIT-001-名字自带高危坑.md: `severity: hight` 应为 high / medium / low"])


def test_lint_refuses_a_layer_no_card_declares(vault: Path) -> None:
    _sync()
    _replace(vault, f"{CARDS}/03-card.md", "layer: 04-runtime", "layer: 03-presets-typo")
    assert _lint()[:2] == ([], ["wiki/layers/03-card.md: `layer: 03-presets-typo` 不是任何开发卡声明的层 id"])


def test_lint_reports_two_pits_claiming_the_same_number(vault: Path) -> None:
    # Two branches can each pick the next free number; the clash only shows at merge.
    _sync()
    (vault / f"{PITS}/PIT-005-另一个同号坑.md").write_text(
        _pit(5, "另一个同号坑", "low", "01-base"), encoding="utf-8", newline="\n"
    )
    _sync()
    assert _lint()[:2] == (
        [],
        ["PIT 编号重复：['PIT-005-另一个同号坑', 'PIT-005-高危坑']（后来者用 `python scripts/kb.py rename` 改号，再运行 `sync`）"],
    )


def test_lint_reports_a_marker_covering_other_layers_than_the_card_name(vault: Path) -> None:
    # The card grew to cover layer 03; its marker still names 01 and 02 only.
    _sync()
    (vault / f"{CARDS}/01-02-card.md").rename(vault / f"{CARDS}/01-03-card.md")
    _replace(vault, INDEX, "[[01-02-card]]", "[[01-03-card]]")
    _sync()
    assert _lint()[:2] == (
        [],
        ['docs/wiki/layers/01-03-card.md: 标记块的 layers 与文件名不一致（文件名覆盖第 01-03 层，标记里是 "01-base 02-auth"）'],
    )


def test_resolved_pit_leaves_the_must_read_lists_but_stays_on_the_map(vault: Path) -> None:
    # ``resolved`` means the pit no longer applies, so nobody must read it before touching a layer.
    _sync()
    _replace(vault, f"{PITS}/PIT-001-名字自带高危坑.md", "status: active", "status: resolved")
    warnings = _lint()[1]
    assert len(_stale(warnings, "坑表")) == 1
    assert len(_stale(warnings, "“动手前必读的坑”清单")) == 2

    _sync()
    table = _read(vault, INDEX)
    assert "| [[PIT-001-名字自带高危坑]]" not in table
    assert "已修复或不再适用（`status: resolved`）：[[PIT-001-名字自带高危坑]]" in table
    assert not any("[[PIT-001-名字自带高危坑]]" in line for line in _card_lines(vault, "01-02-card"))
    errors, warnings, stats = _lint()
    assert (errors, warnings) == ([], [])
    assert stats["pitfalls_total"] == 3


# --- the repository itself ---------------------------------------------------


def test_repository_docs_are_in_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody changed pit Frontmatter without running ``sync`` on the real ``docs/``."""
    root = tmp_path / "repo"
    shutil.copytree(REPO_DIR / "docs", root / "docs")
    shutil.copy2(REPO_DIR / "AGENTS.md", root / "AGENTS.md")
    _point_kb_at(monkeypatch, root)
    before = _snapshot(root)
    assert "已是最新" in _sync()
    assert _snapshot(root) == before


def test_cmd_write_bypasses_cli_over_4kb_and_recovers_from_silent_drop(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PIT-042: >4 KiB payloads skip the CLI ceiling; silent exit-0 drops fall back locally."""
    import argparse
    import subprocess

    log_path = vault / "docs/log.md"
    log_path.write_text("# Log\n", encoding="utf-8", newline="\n")
    cli_calls: list[list[str]] = []

    monkeypatch.setattr(kb, "find_obsidian_cli", lambda: "obsidian.com")
    monkeypatch.setattr(kb, "resolve_vault", lambda _bin, _v: ("test-vault", None))

    def fake_silent_drop(_bin: str, _vault: str, obs_args: list[str]) -> subprocess.CompletedProcess[str]:
        cli_calls.append(obs_args)
        return subprocess.CompletedProcess(args=obs_args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(kb, "run_obsidian", fake_silent_drop)
    ns = argparse.Namespace(vault=None)

    big_entry = "## big\n" + ("中" * 1500)
    assert kb.cmd_write(
        ns,
        ["append", "path=log.md", f"content={big_entry}"],
        lambda: kb._local_append("log.md", big_entry),
        rel_path="log.md",
    ) == 0
    assert cli_calls == []  # skipped CLI directly
    assert big_entry in log_path.read_text(encoding="utf-8")

    small_entry = "## small\n- fallback works"
    assert kb.cmd_write(
        ns,
        ["append", "path=log.md", f"content={small_entry}"],
        lambda: kb._local_append("log.md", small_entry),
        rel_path="log.md",
    ) == 0
    assert len(cli_calls) == 1  # tried CLI, noticed silent no-op, fell back to local write
    assert small_entry in log_path.read_text(encoding="utf-8")


def test_cli_errors_exit_nonzero_even_when_the_cli_returns_zero(
    vault: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PIT-044: the Obsidian CLI prints ``Error: …`` and still exits 0; kb.py must report the failure."""
    import argparse
    import subprocess

    log_path = vault / "docs/log.md"
    log_path.write_text("# Log\n", encoding="utf-8", newline="\n")

    monkeypatch.setattr(kb, "find_obsidian_cli", lambda: "obsidian.com")
    monkeypatch.setattr(kb, "resolve_vault", lambda _bin, _v: ("test-vault", None))

    def cli_answers(stdout: str) -> None:
        monkeypatch.setattr(
            kb,
            "run_obsidian",
            lambda _bin, _vault, obs_args: subprocess.CompletedProcess(
                args=obs_args, returncode=0, stdout=stdout, stderr=""
            ),
        )

    ns = argparse.Namespace(vault=None)
    missing = (
        "Error: Missing required parameter: content=<text>\n"
        "Usage: append [file=<name>] [path=<path>] content=<text> [heading=<name>] [inline]\n"
    )
    not_found = 'Error: File "no-such-note.md" not found.\n'

    # A failed append neither reports success nor falls back to a local write.
    cli_answers(missing)
    assert kb.cmd_write(ns, ["append", "path=log.md", "content="], lambda: 99, rel_path="log.md") == 1
    assert log_path.read_text(encoding="utf-8") == "# Log\n"
    assert "[ERROR] Obsidian 命令行报错" in capsys.readouterr().err

    # The commands that keep [[wikilinks]] consistent fail the same way instead of "succeeding".
    cli_answers(not_found)
    assert kb.cmd_obsidian_passthrough(ns, ["rename", "path=no-such-note.md", "name=whatever"]) == 1
    assert kb.cmd_obsidian_passthrough(ns, ["move", "path=no-such-note.md", "to=wiki/x.md"]) == 1
    cli_answers("Error: Missing required parameter: query=<text>\nUsage: search query=<text>\n")
    assert (
        kb.cmd_search(
            argparse.Namespace(
                vault=None, query="4087", path="", limit=1, json=False, context=False, no_fallback=True
            )
        )
        == 1
    )

    # What the CLI does report as done stays a success.
    cli_answers("Appended to: log.md\n")
    assert kb.cmd_write(ns, ["append", "path=log.md", "content=x"], lambda: 99, rel_path="log.md") == 0
    cli_answers("Renamed: a.md -> b.md\n")
    assert kb.cmd_obsidian_passthrough(ns, ["rename", "path=a.md", "name=b"]) == 0

    # Only the first non-empty line counts: a note body that happens to start a
    # sentence with "Error:", or a search hit that quotes one, is not a CLI failure.
    def reported(stdout: str) -> str | None:
        return kb._cli_failure(subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=""))

    assert reported("---\ntype: pitfall\n---\n\nError: is how this note starts a sentence\n") is None
    assert reported("wiki/pitfalls/PIT-044.md:12: Error: Missing required parameter\n") is None
    assert reported(missing) == "Error: Missing required parameter: content=<text>"
