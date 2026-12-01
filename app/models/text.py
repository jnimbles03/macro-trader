"""Helpers for putting untrusted text (feeds, LLM output) into the brief."""

from __future__ import annotations

import re
import unicodedata

# Cc covers CR, LF, VT, FF, NEL, the file/group/record separators and ESC;
# Zl/Zp are U+2028/U+2029. Terminals and Markdown treat several as new lines.
_BREAK_CATEGORIES = {"Cc", "Zl", "Zp"}

_ORDERED_MARKER = re.compile(r"\d{1,9}(?=[.)])")
_BLOCK_MARKERS = frozenset("#>+-*=_~`<|")


def one_line(text: object) -> str:
    """Collapse ``text`` to a single line with no control characters."""
    if text is None:
        return ""
    s = str(text)
    s = "".join(" " if unicodedata.category(ch) in _BREAK_CATEGORIES else ch for ch in s)
    return " ".join(s.split())


def md_inline(text: object) -> str:
    """One line that cannot open a Markdown block (heading, list, quote, fence).

    Use where the text starts a line or a list item in the rendered brief.
    """
    s = one_line(text)
    m = _ORDERED_MARKER.match(s)
    if m:
        return f"{s[:m.end()]}\\{s[m.end():]}"
    if s and s[0] in _BLOCK_MARKERS:
        return f"\\{s}"
    return s
