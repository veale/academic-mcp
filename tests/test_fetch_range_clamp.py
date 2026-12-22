"""Range-mode clamping tests for _apply_mode_filter.

range_start / range_end arrive unvalidated from the MCP caller, so
_apply_mode_filter must clamp them into [0, len(text)] instead of letting
Python slicing wrap negative indices around or report out-of-range bounds
verbatim in fa.range_chars.
"""

from types import SimpleNamespace

from academic_mcp.core import fetch as core_fetch
from academic_mcp.config import config

_TEXT = "0123456789" * 50  # 500 chars


def _cached(text=_TEXT):
    return SimpleNamespace(
        doi="10.0000/range-clamp",
        text=text,
        source="test",
        sections=[],
        section_detection="test",
        word_count=len(text.split()),
        metadata={},
    )


def _range(start, end, text=_TEXT):
    fa = core_fetch._apply_mode_filter(_cached(text), "range", None, start, end)
    return fa


def test_negative_start_clamps_to_zero():
    fa = _range(-5, 10)
    assert fa.range_chars == (0, 10)
    assert fa.text == _TEXT[:10]


def test_start_beyond_end_of_text_gives_empty_slice():
    fa = _range(9999, None)
    assert fa.range_chars == (len(_TEXT), len(_TEXT))
    assert fa.text == ""


def test_end_before_start_clamps_up_to_start():
    fa = _range(10, 5)
    assert fa.range_chars == (10, 10)
    assert fa.text == ""


def test_negative_end_clamps_up_to_start():
    fa = _range(10, -3)
    assert fa.range_chars == (10, 10)
    assert fa.text == ""


def test_end_beyond_text_clamps_to_length():
    fa = _range(5, 9999)
    assert fa.range_chars == (5, len(_TEXT))
    assert fa.text == _TEXT[5:]


def test_in_range_bounds_unchanged():
    fa = _range(50, 300)
    assert fa.range_chars == (50, 300)
    assert fa.text == _TEXT[50:300]


def test_defaults_when_both_omitted():
    fa = _range(None, None)
    assert fa.range_chars == (0, min(config.max_context_length, len(_TEXT)))
    assert fa.text == _TEXT[: fa.range_chars[1]]
