"""Pull the most recent launch token out of DSH container logs.

Pure functions over text: no Docker, no clock, and no exception ever carries
log content. DSH prints one ``dsh web: http://<host>:<port>/?token=...`` line
per start, so a restarted container holds several tokens and only the newest
one is valid.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from app.runtime.base import LOG_TAIL_LINES

_LAUNCH_LINE = re.compile(r"dsh web:\s+(?P<url>https?://\S+)")


def tail_lines(text: str, max_lines: int = LOG_TAIL_LINES) -> list[str]:
    """The last ``max_lines`` lines of ``text``.

    A line ends at a newline, which is also how Docker counts ``tail``. Scans
    backwards instead of splitting everything, so a much larger log still
    costs one pass bounded by ``max_lines``.
    """
    if max_lines < 1:
        return []
    # A trailing newline terminates the last line; it does not open a new one.
    position = len(text) - 1 if text.endswith("\n") else len(text)
    for _ in range(max_lines):
        position = text.rfind("\n", 0, position)
        if position == -1:
            return text.splitlines()
    return text[position + 1 :].splitlines()


def extract_launch_token(logs: str, *, max_lines: int = LOG_TAIL_LINES) -> str | None:
    """Token from the last ``dsh web:`` line that carries one, or ``None``.

    A matching line without a usable token never replaces an earlier find, so
    a truncated last line cannot wipe out the only token in the log.
    """
    token: str | None = None
    for line in tail_lines(logs, max_lines):
        match = _LAUNCH_LINE.search(line)
        if match is None:
            continue
        found = _token_in(match["url"])
        if found is not None:
            token = found
    return token


def _token_in(url: str) -> str | None:
    try:
        values = parse_qs(urlsplit(url).query, keep_blank_values=True).get("token")
    except ValueError:  # malformed URL: not a launch line we can use
        return None
    if values and values[0]:
        return values[0]
    return None
