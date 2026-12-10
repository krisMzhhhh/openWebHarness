"""The dependency rules of AGENTS.md red line 2, checked on the sources.

``test_import_order`` fails on a cycle that breaks an import. It does not see
two packages that import each other through different modules: on 2026-12-10
``app.runtime`` took ``derive_llm_token`` from ``app.llm_proxy.tokens`` while
``app.llm_proxy.service`` took ``RuntimeBackend`` from ``app.runtime.base``.
Every import worked, and neither package could move without the other. The
token now lives in ``app.auth.llm_tokens``; this file fails the next such pair
on its shape, and fails a helper that turns up defined in a second module.

``app`` is read with ``ast`` and nothing is imported from the project, so a
broken import cannot hide behind a passing test.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"

# Only these two packages answer requests; everything below them is reached
# through an interface (red line 2).
_OUTERMOST = {"routes", "proxy"}

# Functions still defined in two modules, with where. Shrink it as they are
# extracted into one home; a new entry means something was copied, not shared.
_KNOWN_DUPLICATES: dict[str, set[str]] = {
    "_extract_bearer": {"app.llm_proxy.service", "app.routes.companion"},
    "_to_naive_utc": {"app.llm_proxy.store", "app.runtime.duration"},
}


def _module_of(path: Path) -> str:
    parts = list(path.relative_to(APP_DIR.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package_of(module: str) -> str:
    """The package a module belongs to: ``auth`` for ``app.auth.tokens``, ``config`` for ``app.config``.

    A single-file module stands alone. Grouping ``config``, ``audit`` and
    ``main`` into one node would join the lowest module with the entry point
    that imports everything — a cycle by construction.
    """
    parts = module.split(".")[1:]
    return parts[0] if parts else module


def _scan() -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    """Per module: the ``app`` modules it imports, the outside packages it imports, its top-level functions."""
    paths = sorted(path for path in APP_DIR.rglob("*.py") if "__pycache__" not in path.parts)
    names = {_module_of(path) for path in paths} | {"app"}
    inside: dict[str, set[str]] = {name: set() for name in names}
    outside: dict[str, set[str]] = {name: set() for name in names}
    functions: dict[str, set[str]] = defaultdict(set)

    for path in paths:
        module = _module_of(path)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                functions[node.name].add(module)
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    if node.module:
                        targets = [f"{node.module}.{alias.name}" for alias in node.names]
                else:
                    base = module.split(".")
                    # ``from . import x`` in ``app/p/__init__.py`` means ``app.p.x``.
                    if path.name != "__init__.py":
                        base.pop()
                    base = base[: len(base) - (node.level - 1)]
                    prefix = ".".join(base)
                    targets = [f"{prefix}.{alias.name}" for alias in node.names]
            for target in targets:
                if target.split(".")[0] != "app":
                    outside[module].add(target.split(".")[0])
                elif target in names:
                    inside[module].add(target)
                elif "." in target:
                    inside[module].add(target.rsplit(".", 1)[0])
    return inside, outside, functions


def _cycles(graph: Mapping[str, set[str]]) -> list[list[str]]:
    """Strongly connected components with more than one member (Tarjan)."""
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


def _describe(graph: Mapping[str, set[str]], cycles: list[list[str]]) -> str:
    lines = []
    for component in cycles:
        members = set(component)
        edges = sorted(
            f"{module} -> {target}"
            for module in component
            for target in graph.get(module, ())
            if target in members
        )
        lines.append(" / ".join(component) + ": " + "; ".join(edges))
    return "\n".join(lines)


def test_packages_depend_in_one_direction_only() -> None:
    inside, _, _ = _scan()
    assert len(inside) >= 40, f"the scan found only {len(inside)} modules; APP_DIR moved?"
    packages: dict[str, set[str]] = defaultdict(set)
    for module, targets in inside.items():
        for target in targets:
            if _package_of(target) != _package_of(module):
                packages[_package_of(module)].add(_package_of(target))
    cycles = _cycles(packages)
    assert not cycles, "packages import each other:\n" + _describe(packages, cycles)


def test_no_two_modules_import_each_other() -> None:
    inside, _, _ = _scan()
    cycles = _cycles(inside)
    assert not cycles, "modules import each other:\n" + _describe(inside, cycles)


def test_routes_and_proxy_never_reach_the_database_directly() -> None:
    """Red line 2: no ``User`` table and no SQL below the interfaces. (``docker``: test_layer1_base.)"""
    inside, outside, _ = _scan()
    offenders = []
    for module in inside:
        if _package_of(module) in _OUTERMOST:
            offenders += [f"{module}: import {name}" for name in sorted(outside[module] & {"sqlalchemy"})]
            offenders += [
                f"{module}: {target}"
                for target in sorted(inside[module])
                if target == "app.db" or target.startswith("app.db.")
            ]
    assert offenders == [], (
        "routes/ and proxy/ go to the database themselves instead of through an interface:\n"
        + "\n".join(offenders)
    )


def test_a_function_is_defined_in_one_module_only() -> None:
    _, _, functions = _scan()
    twice = {name: modules for name, modules in functions.items() if len(modules) > 1}
    assert twice == _KNOWN_DUPLICATES, (
        "a function is defined in more than one module. A new name here was copied:"
        " move it to one home and import it. A name gone from here was extracted:"
        f" delete it from _KNOWN_DUPLICATES.\n{twice}"
    )
