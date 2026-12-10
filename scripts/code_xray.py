#!/usr/bin/env python3
"""Structural X-ray of ``gateway/app``: size, long functions, package graph, hidden wiring, copy-paste.

Read-only and standard-library only: parses the sources with ``ast`` and imports
nothing from the project. It measures; it judges nothing. Whether the structure
is allowed is decided by ``gateway/tests/test_structure.py``, and the baseline
these numbers are compared against is in ``docs/wiki/contracts/分层与解耦契约.md``.

Usage (repo root)::

    uv run python scripts/code_xray.py
"""

from __future__ import annotations

import ast
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "gateway" / "app"
TESTS_DIR = REPO_ROOT / "gateway" / "tests"
LONG_FUNCTION_LINES = 100
LONG_FUNCTION_SHOWN = 12
MODULES_SHOWN = 12
COPY_WINDOW_LINES = 6
COPY_PAIRS_SHOWN = 8


def module_name(path: Path) -> str:
    parts = list(path.relative_to(APP_DIR.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def package_of(module: str) -> str:
    """``auth`` for ``app.auth.tokens``; a single-file module such as ``app.config`` stands alone."""
    parts = module.split(".")[1:]
    return parts[0] if parts else module


def code_lines(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.strip() and not line.strip().startswith("#"))


def scan() -> dict[str, dict]:
    """One entry per module: ``lines``, ``functions`` (length, name, line), ``imports``, ``state``."""
    info: dict[str, dict] = {}
    for path in sorted(p for p in APP_DIR.rglob("*.py") if "__pycache__" not in p.parts):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        module = module_name(path)
        functions: list[tuple[int, str, int]] = []
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                functions.append((node.end_lineno - node.lineno + 1, node.name, node.lineno))
            elif isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imports.add(node.module)
        info[module] = {
            "lines": code_lines(text),
            "functions": functions,
            "imports": imports,
            "state": len(re.findall(r"\bapp\.state\b", text)),
        }
    return info


def strongly_connected(graph: dict[str, set[str]]) -> list[list[str]]:
    """Components with more than one member (Tarjan): the nodes that import each other."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    found: list[list[str]] = []
    counter = 0

    def strongconnect(vertex: str) -> None:
        nonlocal counter
        index[vertex] = low[vertex] = counter
        counter += 1
        stack.append(vertex)
        on_stack.add(vertex)
        for successor in graph.get(vertex, ()):
            if successor not in index:
                strongconnect(successor)
                low[vertex] = min(low[vertex], low[successor])
            elif successor in on_stack:
                low[vertex] = min(low[vertex], index[successor])
        if low[vertex] == index[vertex]:
            component = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == vertex:
                    break
            if len(component) > 1:
                found.append(sorted(component))

    for vertex in graph:
        if vertex not in index:
            strongconnect(vertex)
    return found


def heading(number: int, title: str) -> None:
    print()
    print("=" * 96)
    print(f"{number}. {title}")


def main() -> int:
    info = scan()
    modules = set(info) | {"app"}
    # module -> the ``app`` modules it imports
    graph: dict[str, set[str]] = {}
    packages: dict[str, set[str]] = defaultdict(set)
    for module, entry in info.items():
        targets = set()
        for imported in entry["imports"]:
            if imported.split(".")[0] != "app":
                continue
            while imported not in modules and "." in imported:
                imported = imported.rsplit(".", 1)[0]
            if imported in modules and imported != module:
                targets.add(imported)
        graph[module] = targets
        for target in targets:
            if package_of(target) != package_of(module):
                packages[package_of(module)].add(package_of(target))

    total = sum(entry["lines"] for entry in info.values())
    all_functions = sorted(
        (length, name, module) for module, entry in info.items() for length, name, _ in entry["functions"]
    )
    state_total = sum(entry["state"] for entry in info.values())
    defined_in: dict[str, set[str]] = defaultdict(set)
    windows: dict[str, set[str]] = defaultdict(set)

    heading(1, "SIZE (code lines = non-blank, non-comment)")
    by_package: Counter[str] = Counter()
    for module, entry in info.items():
        by_package[package_of(module)] += entry["lines"]
    print(f"   modules: {len(info)} | code lines: {total} | packages: {len(by_package)}")
    print("   per package:", ", ".join(f"{name} {lines}" for name, lines in by_package.most_common()))
    print(f"   {MODULES_SHOWN} largest modules:")
    for module, entry in sorted(info.items(), key=lambda item: -item[1]["lines"])[:MODULES_SHOWN]:
        print(f"      {entry['lines']:5}  {module:36} app.state refs: {entry['state']}")

    heading(2, f"LONG FUNCTIONS (over {LONG_FUNCTION_LINES} lines)")
    for length, name, module in all_functions[::-1][:LONG_FUNCTION_SHOWN]:
        print(f"      {length:4}  {module}.{name}")
    over = [name for length, name, _ in all_functions if length > LONG_FUNCTION_LINES]
    print(f"   over {LONG_FUNCTION_LINES} lines: {len(over)} of {len(all_functions)} functions")

    heading(3, "DEPENDENCIES BETWEEN PACKAGES (a -> b: a imports b)")
    for source in sorted(packages):
        print(f"      {source:11} -> {', '.join(sorted(packages[source]))}")
    print("   import cycles among packages:", strongly_connected(packages) or "none")
    print("   import cycles among modules:", strongly_connected(graph) or "none")

    heading(4, "HIDDEN WIRING (collaborators fetched through app.state instead of a parameter)")
    print(f"   app.state references: {state_total} in {sum(1 for e in info.values() if e['state'])} modules")
    for module, entry in sorted(info.items(), key=lambda item: -item[1]["state"])[:6]:
        if entry["state"]:
            print(f"      {entry['state']:3}  {module}")

    heading(5, "COPY-PASTE")
    for path in sorted(p for p in APP_DIR.rglob("*.py") if "__pycache__" not in p.parts):
        module = module_name(path)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                defined_in[node.name].add(module)
        normal: list[str] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if len(line) < 14 or line.startswith(("#", '"""', "'''", "def ", "async def ")):
                continue
            normal.append(re.sub(r"\s+", " ", line))
        for start in range(len(normal) - COPY_WINDOW_LINES + 1):
            windows["\n".join(normal[start : start + COPY_WINDOW_LINES])].add(module)
    for name, where in sorted(defined_in.items()):
        if len(where) > 1:
            print(f"      function {name} defined in: {', '.join(sorted(where))}")
    pairs: Counter[tuple[str, str]] = Counter()
    for where in windows.values():
        ordered = sorted(where)
        if len(ordered) > 1:
            for first in range(len(ordered)):
                for second in range(first + 1, len(ordered)):
                    pairs[(ordered[first], ordered[second])] += 1
    print(f"   identical {COPY_WINDOW_LINES}-line windows shared by two modules: {sum(pairs.values())}")
    for (first, second), count in pairs.most_common(COPY_PAIRS_SHOWN):
        print(f"      {count:3}  {first} <-> {second}")

    heading(6, "TESTS")
    files = sorted(TESTS_DIR.glob("test_*.py"))
    test_lines = 0
    test_functions = 0
    for path in files:
        text = path.read_text(encoding="utf-8")
        test_lines += code_lines(text)
        test_functions += sum(
            1
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test_")
        )
    print(f"   {len(files)} files, {test_functions} test functions, {test_lines} code lines")
    print(f"   test lines / app lines: {test_lines / total:.2f}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
