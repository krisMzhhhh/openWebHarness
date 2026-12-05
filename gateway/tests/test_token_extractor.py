"""Layer-4 acceptance for the launch-token scanner: last line wins, bounded, never raises."""

from __future__ import annotations

import pytest

from app.runtime.base import LOG_TAIL_LINES
from app.runtime.token_extractor import extract_launch_token, tail_lines


def _launch(token: str, host: str = "172.17.0.2") -> str:
    return f"dsh web: http://{host}:3080/?token={token}"


# --- extract_launch_token -----------------------------------------------------


def test_returns_the_token_of_the_single_launch_line() -> None:
    assert extract_launch_token("noise\n" + _launch("abc123") + "\n") == "abc123"


def test_last_launch_line_wins_after_a_restart() -> None:
    """过关标准: logs with several launches yield the newest token only."""
    logs = "\n".join([_launch("stale-1"), "listening", _launch("stale-2"), _launch("current")])
    assert extract_launch_token(logs) == "current"


def test_launch_log_text_can_be_bytes_decoded_or_plain() -> None:
    raw = (_launch("t0k") + "\n").encode("utf-8")
    assert extract_launch_token(raw.decode("utf-8")) == "t0k"


def test_public_url_prefix_and_https_launch_urls() -> None:
    line = "dsh web: https://portal.local/u/alice/?token=tok.~_-xyz"
    assert extract_launch_token(line) == "tok.~_-xyz"


def test_token_is_the_decoded_query_value() -> None:
    # Decoded like any query parameter; the handshake encodes it again. Real
    # tokens are URL-safe, so for them this is the identity.
    assert extract_launch_token(_launch("a+b%2Fc%3D")) == "a b/c="
    assert extract_launch_token(_launch("QbGNjLnJeNyNa5KiQOu8-ww9bF7wFeWX")) == (
        "QbGNjLnJeNyNa5KiQOu8-ww9bF7wFeWX"
    )


@pytest.mark.parametrize(
    "line",
    [
        "dsh web: http://h:3080/?access_token=nope",  # a different parameter
        "dsh web: http://h:3080/?launch-token=nope",
        "dsh web: http://h:3080/?token=",  # blank
        "dsh web: http://h:3080/?a=1&token=&b=2",
    ],
)
def test_only_a_non_empty_token_parameter_counts(line: str) -> None:
    assert extract_launch_token(line) is None


def test_token_among_other_query_parameters() -> None:
    assert extract_launch_token("dsh web: http://h:3080/?a=1&token=real&b=2") == "real"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        "dsh web: listening on 172.17.0.2 over plain HTTP",
        "token=not-a-launch-line",
        "dsh web: http://h:3080/",  # launch line without a token
        "dsh  web: http://h:3080/?token=two-spaces",  # not the upstream wording
        "my-dsh web: http://h:3080/?token=",
        "dsh web: ftp://h/?token=x",  # not http(s)
        "dsh web: /?token=x",
    ],
)
def test_no_usable_launch_line_means_no_token(text: str) -> None:
    assert extract_launch_token(text) is None


def test_only_the_last_2000_lines_are_scanned() -> None:
    """The window is the upstream default of 2000 lines [上游默认配置]."""
    stale = _launch("outside-window") + "\n"
    filler = "noise line\n" * LOG_TAIL_LINES
    assert extract_launch_token(stale + filler) is None
    assert extract_launch_token(filler + _launch("inside")) == "inside"
    # The line just inside the window still counts.
    assert extract_launch_token(filler[:-len("noise line\n")] + stale + "noise line\n") == (
        "outside-window"
    )


def test_window_is_caller_adjustable_and_can_be_empty() -> None:
    assert extract_launch_token(_launch("x"), max_lines=0) is None
    assert extract_launch_token("a\nb\n" + _launch("x"), max_lines=3) == "x"


def test_truncated_last_line_does_not_hide_the_previous_token() -> None:
    logs = _launch("usable") + "\ndsh web: http://h:3080/?to"
    assert extract_launch_token(logs) == "usable"


def test_timestamped_and_crlf_logs() -> None:
    stamped = f"2026-12-05T08:00:00.000000000Z {_launch('tok')}\r\n"
    assert extract_launch_token(stamped) == "tok"


@pytest.mark.parametrize(
    "text",
    [
        "dsh web: http://[::1:?token=%zz",  # unparsable URL
        "dsh web: http://?token=%",
        "dsh web: ",
        "%",
        "\x00dsh web: http://h/?token=\x00",
    ],
)
def test_hostile_input_never_raises(text: str) -> None:
    assert isinstance(extract_launch_token(text), (str, type(None)))


def test_a_much_larger_log_stays_bounded_in_time_and_result() -> None:
    text = ("filler\n" * 200_000) + _launch("newest") + "\n"
    assert extract_launch_token(text) == "newest"


# --- tail_lines ----------------------------------------------------------------


def test_tail_lines_returns_exactly_the_requested_tail() -> None:
    assert tail_lines("a\nb\nc\n", 2) == ["b", "c"]
    assert tail_lines("a\nb\nc", 2) == ["b", "c"]
    assert tail_lines("a\nb\nc\n", 5) == ["a", "b", "c"]
    assert tail_lines("", 3) == []
    assert tail_lines("a\nb\nc\n", 0) == []
    assert tail_lines("a\r\nb\r\n", 1) == ["b"]


def test_tail_lines_matches_splitlines_on_the_tail() -> None:
    """A line ends at a newline, which is also how Docker counts ``tail``."""
    for text in ("", "a", "a\n", "a\nb", "a\nb\n", "\n\n\n", "x" * 50 + "\n" + "y"):
        for window in (1, 2, 3):
            assert tail_lines(text, window) == text.splitlines()[-window:]


def test_tail_lines_does_not_materialise_a_huge_head() -> None:
    text = "x" * 2_000_000 + "\n" + "y\n" * 10
    assert tail_lines(text, 10) == ["y"] * 10
