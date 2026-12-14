"""Page templates: read on first use, filled by escaped string replacement.

Kept apart from ``app.routes.common`` on purpose. That module's
``require_admin`` needs ``app.routes.auth``, and ``auth`` renders the login
page — so a template helper placed there would make the two import each other.
Nothing here imports another route module.
"""

from __future__ import annotations

import html
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from fastapi import Request

from app.config import Settings

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"


def accepts_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "").lower()


@lru_cache(maxsize=None)
def _template(name: str) -> str:
    """A page template, read the first time a page is served rather than at import, then kept."""
    return (_TEMPLATES_DIR / name).read_text(encoding="utf-8")


def render(
    settings: Settings, name: str, *, raw: Mapping[str, str] | None = None, **fields: str
) -> str:
    """The page ``name`` with every ``<!--field-->`` replaced.

    The deployment's name goes into ``<!--brand-->`` first and unconditionally, so no
    page can leave it out or spell it another way. Then each of ``fields``, escaped
    for HTML. Last the fragments in ``raw``, which are HTML already: constants of the
    calling module, or ``script_json`` for a script block. An escaped value can never
    spell a placeholder, so the order keeps one field from opening another.
    """
    body = _template(name).replace("<!--brand-->", html.escape(settings.brand_name, quote=True))
    for key, value in fields.items():
        body = body.replace(f"<!--{key}-->", html.escape(value, quote=True))
    for key, value in (raw or {}).items():
        body = body.replace(f"<!--{key}-->", value)
    return body


def script_json(data: object) -> str:
    """``data`` for a ``<!--boot-->`` placeholder inside ``<script type="application/json">``.

    ``<`` and ``&`` are escaped so no value can close the element or start an
    entity, whatever an API or a username contains. The result must not go
    through ``render`` as a field: a script block does not decode entities.
    """
    text = json.dumps(data, ensure_ascii=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
