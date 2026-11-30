"""Whole-token term matching for headline and source-name gates.

Substring checks let short terms hide inside unrelated words (`ism` in
"criticism", `gold` in "Goldman", `fed` in "FedEx"). These helpers only match
a term when it stands as its own token, after folding away markup, entities,
invisible format characters, and combining marks that could otherwise split a
word in two for the matcher while it still reads as one word to a person or
a model.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Iterable

_INLINE_TAG = re.compile(
    r"</?(?:a|abbr|b|bdi|bdo|cite|code|data|del|dfn|em|font|i|ins|kbd|mark|q|s|samp|"
    r"small|span|strike|strong|sub|sup|time|tt|u|var|wbr)\b[^>]*>",
    re.IGNORECASE,
)
_ANY_TAG = re.compile(r"<[^>]*>")


def normalize_text(text: str) -> str:
    # Inline tags sit inside words ("Fed<b></b>Ex"), so they are removed
    # outright; block-level tags separate words and become a space.
    text = _INLINE_TAG.sub("", text)
    text = _ANY_TAG.sub(" ", text)
    for _ in range(3):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        ch for ch in text
        if unicodedata.category(ch) != "Cf" and not unicodedata.category(ch).startswith("M")
    )


def _term_body(term: str) -> str:
    return r"\s+".join(re.escape(word) for word in normalize_text(term).split())


def compile_terms(exact: Iterable[str] = (), pluralizable: Iterable[str] = ()) -> re.Pattern[str]:
    """Build a pattern that matches any term as a whole token.

    `exact` terms match only as written. `pluralizable` terms may also carry a
    trailing `s`/`es`. Neither kind matches inside a longer word.
    """
    alternatives = [_term_body(t) for t in exact]
    alternatives += [_term_body(t) + r"(?:e?s)?" for t in pluralizable]
    if not alternatives:
        raise ValueError("compile_terms needs at least one term")
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)")


def contains_term(pattern: re.Pattern[str], *texts: str | None) -> bool:
    return any(pattern.search(normalize_text(t)) for t in texts if t)
