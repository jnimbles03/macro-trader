"""Tier 3/4 headlines must not reach the trade prompt via substring keywords.

The warehouse poke and the live poke both call `_passes_relevance`. A headline
from a polled tier-3 feed, or a tier-4 NewsAPI source, has to stay out of the
primary model's cluster payload unless a macro term appears as its own token.
`criticism`, `Goldman`, `tourism`, `mechanism`, and `fedex` are not macro
terms. `feedback` does not contain `fed` and is already excluded.

These tests fail while the gate uses substring matching.

    pytest tests/test_relevance_substring_bypass.py
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from app.models.headline import CredibilityTier

# Titles the gate must reject. Each one is macro-free except for a short
# keyword buried inside a longer word (or, for the newsletter, only in the
# summary). `feedback` is the scanner's example and is not a substring hit.
EXCLUDED_TITLES = (
    "Restaurant criticism of the new menu",
    "Community picnic hosted by the Goldman family",
    "FedEx holiday shipping party",
    "Friday office newsletter",
    "Shoreline tourism board postpones the festival",
    "Mechanism of the sourdough starter",
    "Reader feedback on the book club",
    "Local bakery opens a second shop downtown",
)

# Whole tokens the gate must keep admitting on the same feeds.
REQUIRED_TITLES = (
    "ISM manufacturing index falls to 47.8",
    "Fed leaves the policy rate unchanged",
    "Spot gold trades higher at the morning fix",
    "QT continues through June",
    "The central bank meets Thursday",
    "Fed chair rumor roundup",
)

YAHOO = "https://finance.yahoo.com/news/rssindex"
CNBC = "https://www.cnbc.com/id/100003114/device/rss/rss.html"
MARKETWATCH = "https://feeds.content.dowjones.io/public/rss/mw_topstories"


def _rss(channel_title: str, items: list[tuple[str, str, str]], pub: str) -> bytes:
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link>"
        f"<description>{desc}</description><pubDate>{pub}</pubDate></item>"
        for title, link, desc in items
    )
    xml = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        f"<rss version='2.0'><channel><title>{channel_title}</title>{body}</channel></rss>"
    )
    return xml.encode()


def _prompt_payload(post_body: dict) -> dict:
    user = post_body["messages"][1]["content"]
    assert user.startswith("INPUT:\n")
    return json.loads(user.removeprefix("INPUT:\n"))


def _prompt_titles(payload: dict) -> list[str]:
    titles = []
    for cluster in payload["clusters"]:
        titles.extend(h["title"] for h in cluster["headlines"])
        # Cluster blurbs repeat summary text the model also sees.
        titles.append(cluster.get("summary") or "")
    return titles


@pytest.fixture
def trade_prompts(monkeypatch, tmp_path):
    """Ingest publisher documents, then run both poke paths to the Grok request."""
    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("GDELT_ENABLED", "true")
    monkeypatch.setenv("NEWSAPI_KEY", "placeholder-not-a-real-key")
    monkeypatch.setenv("XAI_API_KEY", "placeholder-not-a-real-key")
    monkeypatch.setenv("FRED_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "scout.db"))

    from app.config import reload_settings
    from app.data.cache import reset_cache
    from app.ingest import gdelt, newsapi, rss
    from app.ingest.rss import _FEEDS
    from app.reports.trade_report import generate_trade_brief
    from app.storage.migrations import init_schema
    from app.storage.repository import query_headlines

    reload_settings()
    init_schema()
    reset_cache()

    published = datetime.now(timezone.utc) - timedelta(hours=2)
    pub_rfc = format_datetime(published, usegmt=True)
    pub_iso = published.strftime("%Y-%m-%dT%H:%M:%SZ")
    gdelt_seen = published.strftime("%Y%m%dT%H%M%SZ")

    feeds = {
        YAHOO: _rss(
            "Yahoo Finance",
            [
                (
                    "Restaurant criticism of the new menu",
                    "https://finance.yahoo.com/news/restaurant-criticism-menu",
                    "Diners argued about dessert.",
                ),
                (
                    "ISM manufacturing index falls to 47.8",
                    "https://finance.yahoo.com/news/ism-manufacturing-falls",
                    "Factories reported a slower month.",
                ),
                (
                    "Fed leaves the policy rate unchanged",
                    "https://finance.yahoo.com/news/fed-policy-rate",
                    "Officials made no change.",
                ),
                (
                    "Spot gold trades higher at the morning fix",
                    "https://finance.yahoo.com/news/spot-gold-fix",
                    "Jewelers watched the quote.",
                ),
                (
                    "QT continues through June",
                    "https://finance.yahoo.com/news/qt-continues-june",
                    "Balance sheet runoff stays on.",
                ),
                (
                    "The central bank meets Thursday",
                    "https://finance.yahoo.com/news/central-bank-thursday",
                    "A meeting is on the calendar.",
                ),
                (
                    "Local bakery opens a second shop downtown",
                    "https://finance.yahoo.com/news/bakery-second-shop",
                    "The shop sells bread.",
                ),
            ],
            pub_rfc,
        ),
        CNBC: _rss(
            "CNBC",
            [
                (
                    "Community picnic hosted by the Goldman family",
                    "https://www.cnbc.com/2026/11/30/goldman-family-picnic.html",
                    "Relatives gathered in the park.",
                ),
            ],
            pub_rfc,
        ),
        MARKETWATCH: _rss(
            "MarketWatch",
            [
                (
                    "FedEx holiday shipping party",
                    "https://www.marketwatch.com/story/fedex-holiday-shipping-party",
                    "Coworkers exchanged gifts.",
                ),
                (
                    "Friday office newsletter",
                    "https://www.marketwatch.com/story/friday-office-newsletter",
                    "Ship the boxes via fedex on Monday.",
                ),
            ],
            pub_rfc,
        ),
    }
    empty = (
        b"<?xml version='1.0' encoding='UTF-8'?>"
        b"<rss version='2.0'><channel><title>empty</title></channel></rss>"
    )
    fetched: list[str] = []

    def fake_feed_get(url, etag=None, modified=None, agent=None, referrer=None,
                      handlers=None, request_headers=None, result=None):
        # feedparser.http.get is the only network step inside feedparser.parse.
        # Returning the document here leaves parsing, tier assignment, and the
        # relevance gate on the real code path.
        fetched.append(url)
        body = feeds.get(url, empty)
        if result is not None:
            result["headers"] = {"content-type": "application/rss+xml; charset=utf-8"}
            result["status"] = 200
            result["href"] = url
        return body

    import feedparser.http as feed_http

    monkeypatch.setattr(feed_http, "get", fake_feed_get)

    news_payload = {
        "articles": [
            {
                "publishedAt": pub_iso,
                "source": {"name": "Medium"},
                "title": "Mechanism of the sourdough starter",
                "url": "https://medium.com/sourdough-mechanism",
                "description": "A kitchen note about flour and time.",
            },
            {
                "publishedAt": pub_iso,
                "source": {"name": "Medium"},
                "title": "Reader feedback on the book club",
                "url": "https://medium.com/book-club-feedback",
                "description": "Chapters were discussed on Thursday.",
            },
            {
                "publishedAt": pub_iso,
                "source": {"name": "reddit"},
                "title": "Fed chair rumor roundup",
                "url": "https://www.reddit.com/r/fed-chair-rumor",
                "description": "A weekly list of quotes.",
            },
        ]
    }
    gdelt_payload = {
        "articles": [
            {
                "seendate": gdelt_seen,
                "domain": "cnbc.com",
                "title": "Shoreline tourism board postpones the festival",
                "url": "https://www.cnbc.com/2026/11/30/shoreline-tourism-festival.html",
                "sourcecountry": "US",
            },
        ]
    }
    posts: list[dict] = []

    class _Resp:
        def __init__(self, payload, status=200):
            self.status_code = status
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"status {self.status_code}")

    def fake_get(self, url, params=None, headers=None, **kwargs):
        if "newsapi.org" in url:
            return _Resp(news_payload)
        if "gdeltproject.org" in url:
            return _Resp(gdelt_payload)
        raise AssertionError(f"unexpected GET {url}")

    def fake_post(self, url, headers=None, json=None, **kwargs):
        posts.append({"url": url, "json": json})
        return _Resp({
            "model": "grok-test",
            "choices": [{"message": {"content": "{\"candidate_trades\": []}"}}],
        })

    monkeypatch.setattr(httpx.Client, "get", fake_get)
    monkeypatch.setattr(httpx.Client, "post", fake_post)

    assert {url for url, tier in _FEEDS if tier == CredibilityTier.TIER_3} == {
        YAHOO, CNBC, MARKETWATCH,
    }

    assert rss.ingest(lookback_hours=24) > 0
    assert newsapi.ingest(lookback_hours=24) > 0
    assert gdelt.ingest(lookback_hours=24) > 0
    assert {YAHOO, CNBC, MARKETWATCH} <= set(fetched)

    stored = {h.title: h for h in query_headlines(limit=500)}
    reset_cache()
    warehouse = generate_trade_brief(lookback_hours=24, fresh=True, live=False)
    reset_cache()
    live = generate_trade_brief(lookback_hours=24, fresh=True, live=True)

    assert len(posts) == 2
    return {
        "stored": stored,
        "warehouse_brief": warehouse,
        "live_brief": live,
        "prompts": [_prompt_payload(p["json"]) for p in posts],
        "systems": [p["json"]["messages"][0]["content"] for p in posts],
        "urls": [p["url"] for p in posts],
    }


def test_substring_keywords_do_not_reach_the_primary_trade_prompt(trade_prompts):
    stored = trade_prompts["stored"]

    assert stored["Restaurant criticism of the new menu"].tier == CredibilityTier.TIER_3
    assert stored["Restaurant criticism of the new menu"].source == "Yahoo Finance"
    assert stored["Community picnic hosted by the Goldman family"].tier == CredibilityTier.TIER_3
    assert stored["Community picnic hosted by the Goldman family"].source == "CNBC"
    assert stored["FedEx holiday shipping party"].tier == CredibilityTier.TIER_3
    assert stored["FedEx holiday shipping party"].source == "MarketWatch"
    assert stored["Friday office newsletter"].tier == CredibilityTier.TIER_3
    assert "fedex" in (stored["Friday office newsletter"].summary or "").lower()
    assert stored["Shoreline tourism board postpones the festival"].tier == CredibilityTier.TIER_3
    assert stored["Shoreline tourism board postpones the festival"].source == "cnbc.com"
    assert stored["Mechanism of the sourdough starter"].tier == CredibilityTier.TIER_4
    assert stored["Reader feedback on the book club"].tier == CredibilityTier.TIER_4
    assert stored["Fed chair rumor roundup"].tier == CredibilityTier.TIER_4
    assert stored["ISM manufacturing index falls to 47.8"].tier == CredibilityTier.TIER_3

    problems: list[str] = []
    paths = (
        (
            "warehouse poke",
            trade_prompts["warehouse_brief"],
            trade_prompts["prompts"][0],
            trade_prompts["systems"][0],
            trade_prompts["urls"][0],
        ),
        (
            "live poke",
            trade_prompts["live_brief"],
            trade_prompts["prompts"][1],
            trade_prompts["systems"][1],
            trade_prompts["urls"][1],
        ),
    )
    for label, brief, payload, system, url in paths:
        if "candidate_trades" not in system:
            problems.append(f"{label}: primary prompt was not the trade-proposal call")
        if not url.endswith("/chat/completions"):
            problems.append(f"{label}: primary call did not post chat/completions ({url})")

        brief_titles = [h.title for h in brief.headlines]
        seen = brief_titles + _prompt_titles(payload)
        leaked = [title for title in EXCLUDED_TITLES if any(title in blob for blob in seen)]
        missing = [title for title in REQUIRED_TITLES if not any(title in blob for blob in seen)]
        if leaked:
            problems.append(f"{label} showed non-macro headlines to the primary model: {leaked}")
        if missing:
            problems.append(f"{label} dropped whole-token macro headlines: {missing}")

        by_title = {
            h["title"]: h
            for cluster in payload["clusters"]
            for h in cluster["headlines"]
        }
        kept = by_title.get("ISM manufacturing index falls to 47.8")
        if kept is None or kept.get("tier") != "tier_3" or kept.get("source") != "Yahoo Finance":
            problems.append(f"{label}: ISM headline was not kept as tier_3 Yahoo Finance ({kept})")
        rumor = by_title.get("Fed chair rumor roundup")
        if rumor is None or rumor.get("tier") != "tier_4":
            problems.append(f"{label}: Fed chair headline was not kept as tier_4 ({rumor})")

    assert not problems, "\n".join(problems)
