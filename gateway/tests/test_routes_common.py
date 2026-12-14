"""The route helpers shared through ``app.routes.common``.

``require_admin`` is exercised on every admin endpoint (401 / 403 in
``test_reaper`` and ``test_layer11_llm_proxy``); this file pins what those
endpoint tests do not: the one body limit, and that a rejected body is never
echoed.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import Response

from app.routes.common import MAX_JSON_BODY, json_error, read_json_object


def _request(body: bytes) -> Request:
    delivered = False

    async def receive() -> dict[str, object]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)


async def _read(body: bytes) -> dict[str, object] | Response:
    return await read_json_object(_request(body))


async def _status(body: bytes) -> int:
    result = await _read(body)
    assert isinstance(result, Response)
    return result.status_code


async def test_a_json_object_up_to_the_limit_is_parsed() -> None:
    # Above the 4096 bytes one of the two former copies allowed: both callers now share one limit.
    padding = "x" * 5000
    result = await _read(f'{{"username": "{padding}"}}'.encode())
    assert result == {"username": padding}
    assert MAX_JSON_BODY == 8192


async def test_a_caller_can_raise_the_limit_without_widening_the_default() -> None:
    padding = "x" * 16384
    body = f'{{"skill": "{padding}"}}'.encode()
    assert await _status(body) == 400
    result = await read_json_object(_request(body), max_bytes=32768)
    assert result == {"skill": padding}


async def test_oversized_malformed_and_non_object_bodies_are_refused() -> None:
    assert await _status(b'{"password": "' + b"x" * (MAX_JSON_BODY + 1) + b'"}') == 400
    assert await _status(b"not json") == 400
    assert await _status(b"[1, 2]") == 400
    assert await _status(b'"a string"') == 400


async def test_a_refused_body_is_never_echoed() -> None:
    secret = b"hunter2-do-not-echo"
    for body in (secret, b'{"password": "hunter2-do-not-echo", ', b'["hunter2-do-not-echo"]'):
        result = await _read(body)
        assert isinstance(result, Response)
        assert result.body == b'{"detail":"invalid request"}'
        assert result.headers["cache-control"] == "no-store"


def test_json_error_is_never_cached() -> None:
    response = json_error(403, "forbidden")
    assert response.status_code == 403
    assert response.body == b'{"detail":"forbidden"}'
    assert response.headers["cache-control"] == "no-store"
