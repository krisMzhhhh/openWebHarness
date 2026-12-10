"""Every ``app`` module must work as the first thing imported.

Importing a submodule runs its package's ``__init__`` first, so reaching from a
low-level module into a high-level package "just for a constant" pulls in that
package's whole dependency chain. On 2026-12-10 ``app.presets.injector`` took
``LLM_TOKEN_ENV`` from ``app.llm_proxy``, which closed a cycle through
``app.runtime.base``: ``app.main`` still started, but ``import app.runtime.base``
or ``import app.proxy.handshake`` in a fresh process raised ``ImportError``.
No offline test saw it, because a session imports ``app`` once, in one order;
a live module whose scaffolding imports something else first did.

Each module is imported first with every ``app`` module forgotten in between,
in a subprocess, so this session's own objects stay intact.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

GATEWAY_DIR = Path(__file__).resolve().parents[1]

_PROBE = """\
import importlib, sys

sys.path.insert(0, sys.argv[1])
for name in sys.argv[2:]:
    for loaded in [key for key in sys.modules if key == "app" or key.startswith("app.")]:
        del sys.modules[loaded]
    try:
        importlib.import_module(name)
    except BaseException as exc:
        print(f"{name}: {exc.__class__.__name__}: {exc}", flush=True)
"""


def _app_modules() -> list[str]:
    names = []
    for path in (GATEWAY_DIR / "app").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        parts = list(path.relative_to(GATEWAY_DIR).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        names.append(".".join(parts))
    return sorted(names)


def test_every_app_module_can_be_the_first_import() -> None:
    modules = _app_modules()
    # The modules that failed when this test was written, and the entry point.
    assert {"app", "app.main", "app.runtime.base", "app.proxy.handshake", "app.presets.injector"} <= set(modules)
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, str(GATEWAY_DIR), *modules],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stderr[-1500:]
    assert not result.stdout.strip(), "imported first, these failed:\n" + result.stdout
