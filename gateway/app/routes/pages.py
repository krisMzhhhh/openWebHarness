"""Page templates: read on first use, filled by escaped string replacement.

Kept apart from ``app.routes.common`` on purpose. That module's
``require_admin`` needs ``app.routes.auth``, and ``auth`` renders the login
page — so a template helper placed there would make the two import each other.
Nothing here imports another route module.
"""

from __future__ import annotations

import html
import json
from functools import lru_cache
from pathlib import Path

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"


@lru_cache(maxsize=None)
def template(name: str) -> str:
    """A page template, read the first time a page is served rather than at import, then kept."""
    return (_TEMPLATES_DIR / name).read_text(encoding="utf-8")


def render(name: str, **fields: str) -> str:
    """The template with each ``<!--field-->`` replaced by its value, escaped for HTML."""
    body = template(name)
    for key, value in fields.items():
        body = body.replace(f"<!--{key}-->", html.escape(value, quote=True))
    return body


def script_json(data: object) -> str:
    """``data`` for a ``<!--boot-->`` placeholder inside ``<script type="application/json">``.

    ``<`` and ``&`` are escaped so no value can close the element or start an
    entity, whatever an API or a username contains. The result must not go
    through ``render``: a script block does not decode entities.
    """
    text = json.dumps(data, ensure_ascii=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
