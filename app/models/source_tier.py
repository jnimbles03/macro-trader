"""Credibility tier lookup from an exact publisher name or an allowlisted domain.

Publisher display names and article hosts are supplied by third parties
(NewsAPI `source.name`, GDELT `domain`, the article URL), so a tier is only
granted on an exact allowlist hit: a normalized name equal to a listed name,
or a host that is a listed domain or one of its subdomains. Anything else is
unknown and callers must treat it as tier 3 (or tier 4).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.models.headline import CredibilityTier

_T1 = CredibilityTier.TIER_1
_T2 = CredibilityTier.TIER_2
_T3 = CredibilityTier.TIER_3
_T4 = CredibilityTier.TIER_4

# Keys are registrable domains (or a fixed subdomain the institution owns, e.g.
# ecb.europa.eu). A host matches a key only when it equals it or ends with
# "." + key, so notreuters.com and reuters.com.attacker.example do not match.
_DOMAIN_TIERS: dict[str, CredibilityTier] = {
    "federalreserve.gov": _T1,
    "treasury.gov": _T1,
    "bls.gov": _T1,
    "bea.gov": _T1,
    "eia.gov": _T1,
    "ecb.europa.eu": _T1,
    "reuters.com": _T1,
    "apnews.com": _T1,
    "ft.com": _T2,
    "wsj.com": _T2,
    "bloomberg.com": _T2,
    "nikkei.com": _T2,
    "politico.com": _T2,
    "politico.eu": _T2,
    "economist.com": _T2,
    "cnbc.com": _T3,
    "marketwatch.com": _T3,
    "reddit.com": _T4,
    "twitter.com": _T4,
    "x.com": _T4,
    "medium.com": _T4,
    "substack.com": _T4,
}

_NAME_TIERS: dict[str, CredibilityTier] = {
    **dict.fromkeys((
        "federal reserve", "federal reserve board", "fed", "fomc",
        "u.s. treasury", "us treasury", "treasury", "u.s. department of the treasury",
        "european council", "european commission", "ecb", "european central bank",
        "boe", "bank of england", "boj", "bank of japan", "pboc", "people's bank of china",
        "bls", "bureau of labor statistics", "bea", "bureau of economic analysis",
        "eia", "u.s. energy information administration", "imf", "world bank",
        "reuters", "ap", "associated press",
    ), _T1),
    **dict.fromkeys((
        "financial times", "ft", "wsj", "wall street journal", "the wall street journal",
        "bloomberg", "nikkei", "nikkei asia", "politico", "the economist",
    ), _T2),
    **dict.fromkeys((
        "trade press", "sector", "cnbc", "marketwatch", "yahoo finance",
    ), _T3),
    **dict.fromkeys((
        "reddit", "twitter", "x", "substack", "telegram", "discord", "medium",
    ), _T4),
}

_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_HOST_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")


def _normalize_name(name: str | None) -> str:
    return " ".join((name or "").lower().split())


def _normalize_host(host: str | None) -> str | None:
    h = (host or "").strip().lower().rstrip(".")
    return h if _HOST_RE.match(h) else None


def tier_for_name(name: str | None) -> CredibilityTier | None:
    """Tier for an exact (case/whitespace-normalized) publisher name, else None."""
    return _NAME_TIERS.get(_normalize_name(name))


def tier_for_host(host: str | None) -> CredibilityTier | None:
    """Tier for a host on the domain allowlist (or a subdomain of one), else None."""
    h = _normalize_host(host)
    if h is None:
        return None
    labels = h.split(".")
    for i in range(len(labels) - 1):
        tier = _DOMAIN_TIERS.get(".".join(labels[i:]))
        if tier is not None:
            return tier
    return None


def url_host(url: str | None) -> str | None:
    """Hostname of an http(s) URL, or None if the URL is malformed or ambiguous."""
    s = str(url or "")
    # Backslashes and control/whitespace characters parse differently across
    # URL parsers; refuse them rather than guess which host was meant.
    if not s or "\\" in s or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return None
    try:
        parts = urlsplit(s)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    return _normalize_host(host)


def tier_for_url(url: str | None) -> CredibilityTier | None:
    """Tier for the article URL's host via the domain allowlist, else None."""
    return tier_for_host(url_host(url))
