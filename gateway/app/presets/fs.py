"""Filesystem helpers shared across preset rendering and release snapshots.

A containerised gateway runs as root on host-mounted ``data/``, while DSH reads
rendered patches and bundled skills as ``node`` (UID 1000). Every directory and
file created for DSH therefore receives explicit world-readable permissions
(``0755`` / ``0644``) before atomic ``os.replace``.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

_REPLACE_ATTEMPTS = 10
_REPLACE_PAUSE_SECONDS = 0.01


def ensure_readable_dir(directory: Path, *, stop_at: Path) -> None:
    """Create ``directory`` and set ``0755`` up to ``stop_at`` so DSH ``node`` can traverse it."""
    resolved_stop = stop_at.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    for level in (directory.resolve(), *directory.resolve().parents):
        if not level.is_relative_to(resolved_stop):
            break
        level.chmod(0o755)


def write_atomic(path: Path, text: str, *, prefix: str = ".owh-") -> None:
    """Write ``text`` atomically with ``0644`` mode so readers never see a partial or ``0600`` file."""
    temporary: Path | None = None
    try:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".tmp")
        temporary = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        _replace_with_retry(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _replace_with_retry(temporary: Path, path: Path) -> None:
    """``os.replace`` that waits for a reader instead of failing (PIT-049).

    On Windows a file another thread has open for reading — the LLM proxy reloads a
    role preset every few seconds — cannot be replaced: the call fails with
    ``PermissionError`` rather than wait. Each attempt pauses a little longer than the
    one before; a refusal that persists is a real permission problem and is raised.
    """
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt + 1 == _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_PAUSE_SECONDS * (attempt + 1))
