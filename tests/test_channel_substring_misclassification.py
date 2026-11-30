"""Channel keywords must match whole words, and a tie must not prefer geopolitical risk.

A tier-1 headline such as "Fed warning lifts yields" or "Stocks move forward" is
publisher text. Ingest stores a channel, clustering groups on that stored
channel, and the brief plus the model prompts read it back. "war" inside
warning, forward, toward, warrant, award, or software is not a geopolitical
story. When a real geopolitical keyword ties a monetary or policy keyword,
the macro channel wins.

These checks fail until that behavior is fixed.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from email.utils import format_datetime
from io import BytesIO

import httpx
import pytest

from app.analysis.headline_classifier import (
    classify_channel,
    cluster_by_channel,
    dedupe,
    score_clusters,
)
from app.models.headline import CredibilityTier
from app.models.option_contract import OptionType
from app.models.trade_idea import (
    SpreadStructure,
    TradeIdea,
    TradeKind,
    TradeLeg,
)

REUTERS_FEED = "https://feeds.reuters.com/reuters/businessNews"


def _configure(monkeypatch, tmp_path, **extra: str) -> None:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "scout.db"))
    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", extra.pop("ANTHROPIC_API_KEY", ""))
    monkeypatch.setenv("NEWSAPI_KEY", "test-placeholder")
    for key, value in extra.items():
        monkeypatch.setenv(key, value)
    from app.config import reload_settings
    from app.data.cache import reset_cache
    from app.storage.migrations import init_schema

    reload_settings()
    reset_cache()
    init_schema()


def _install_reuters_rss(monkeypatch, titles: list[str]) -> None:
    """Serve publisher titles through the real RSS parser, not the network."""
    import feedparser

    published = format_datetime(datetime.now(UTC), usegmt=True)
    items = []
    for index, title in enumerate(titles):
        link = f"https://www.reuters.com/business/headline-{index}"
        items.append(
            f"<item><title>{title}</title><link>{link}</link>"
            f"<pubDate>{published}</pubDate></item>"
        )
    document = (
        "<?xml version='1.0' encoding='utf-8'?>"
        "<rss version='2.0'><channel><title>Reuters Business News</title>"
        + "".join(items)
        + "</channel></rss>"
    ).encode()
    empty = b"<rss version='2.0'><channel><title>empty</title></channel></rss>"
    real_parse = feedparser.parse

    def parse(source, *args, **kwargs):
        if source == REUTERS_FEED:
            return real_parse(BytesIO(document))
        if isinstance(source, str) and source.startswith(("http://", "https://")):
            return real_parse(BytesIO(empty))
        return real_parse(source, *args, **kwargs)

    monkeypatch.setattr(feedparser, "parse", parse)


def _http_client(monkeypatch, module, body: dict, host: str) -> list[str]:
    seen: list[str] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        assert request.url.host == host
        return httpx.Response(200, json=body)

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "Client", factory)
    return seen


def _stored() -> dict[str, str]:
    from app.storage.repository import query_headlines

    rows = query_headlines(limit=50)
    return {h.title: h.category for h in rows}


def _pipeline(lookback_hours: int = 24):
    from app.analysis.causal_engine import run_causal_engine
    from app.analysis.regime_detector import detect_regime
    from app.data.news_ingest import fetch_recent_headlines

    raw = fetch_recent_headlines(lookback_hours=lookback_hours, fresh=True, live=False)
    headlines = dedupe(raw)
    clusters = score_clusters(cluster_by_channel(headlines))
    regime = detect_regime(clusters, [])
    return headlines, clusters, regime, run_causal_engine


@pytest.mark.parametrize(
    ("title", "summary", "expected"),
    [
        ("Fed warning lifts yields", None, "monetary_policy"),
        ("FED WARNING LIFTS YIELDS", None, "monetary_policy"),
        ("Stocks move forward", None, "other"),
        ("Prices drift toward a pause", None, "other"),
        ("Warning on inventories", None, "other"),
        ("Court warrant issued", None, "other"),
        ("Film award lifts spirits", None, "other"),
        ("Software update ships", None, "other"),
        ("Morning wrap", "Fed warning lifts yields", "monetary_policy"),
        ("Desk note", "Stocks move forward after the open", "other"),
        ("A new war starts", None, "geopolitical_risk"),
        ("Headline: war", None, "geopolitical_risk"),
        ("Missile strike in the Red Sea", None, "geopolitical_risk"),
        ("Interest rate and war", None, "monetary_policy"),
        ("Powell discusses war", None, "central_bank_communication"),
        ("CPI and war", None, "inflation"),
        ("FOMC and missile", None, "monetary_policy"),
    ],
)
def test_classify_channel_word_boundary_and_tie_break(title, summary, expected):
    assert classify_channel(title, summary) == expected


def test_rss_reuters_feed_stores_publisher_channel(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    titles = [
        "Fed warning lifts yields",
        "Stocks move forward",
        "A new war starts",
        "Interest rate and war",
    ]
    _install_reuters_rss(monkeypatch, titles)
    from app.ingest import rss

    inserted = rss.ingest(lookback_hours=24)
    assert inserted == len(titles)

    stored = _stored()
    assert stored["Fed warning lifts yields"] == "monetary_policy"
    assert stored["Stocks move forward"] == "other"
    assert stored["A new war starts"] == "geopolitical_risk"
    assert stored["Interest rate and war"] == "monetary_policy"

    from app.storage.repository import query_headlines

    rows = query_headlines(limit=20)
    assert {h.source for h in rows} == {"Reuters Business News"}
    assert {h.tier for h in rows} == {CredibilityTier.TIER_1}

    headlines, clusters, _, _ = _pipeline()
    by_title = {h.title: h for h in headlines}
    assert set(by_title) == set(titles)
    channel_of = {}
    for cluster in clusters:
        for headline in cluster.headlines:
            channel_of[headline.title] = cluster.channel
    assert channel_of["Fed warning lifts yields"] == "monetary_policy"
    assert channel_of["Stocks move forward"] == "other"
    assert channel_of["A new war starts"] == "geopolitical_risk"
    assert channel_of["Interest rate and war"] == "monetary_policy"
    forward = next(c for c in clusters if any(h.title == "Stocks move forward" for h in c.headlines))
    assert forward.vol_potential == 0.4


def test_gdelt_reuters_article_uses_same_classifier(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    body = {
        "articles": [
            {
                "title": "Stocks move forward",
                "seendate": stamp,
                "domain": "reuters.com",
                "url": "https://www.reuters.com/markets/stocks-move-forward",
                "sourcecountry": "US",
            },
            {
                "title": "Fed warning lifts yields",
                "seendate": stamp,
                "domain": "reuters.com",
                "url": "https://www.reuters.com/markets/fed-warning-lifts-yields",
                "sourcecountry": "US",
            },
            {
                "title": "FOMC and missile",
                "seendate": stamp,
                "domain": "reuters.com",
                "url": "https://www.reuters.com/markets/fomc-and-missile",
                "sourcecountry": "US",
            },
        ]
    }
    from app.ingest import gdelt

    seen = _http_client(monkeypatch, gdelt, body, "api.gdeltproject.org")
    inserted = gdelt.ingest(lookback_hours=24)
    assert seen == ["api.gdeltproject.org"]
    assert inserted == 3
    stored = _stored()
    assert stored["Stocks move forward"] == "other"
    assert stored["Fed warning lifts yields"] == "monetary_policy"
    assert stored["FOMC and missile"] == "monetary_policy"

    from app.storage.repository import query_headlines

    rows = query_headlines(limit=10)
    assert {h.source for h in rows} == {"reuters.com"}
    assert {h.tier for h in rows} == {CredibilityTier.TIER_1}


def test_newsapi_summary_uses_same_classifier(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {
        "articles": [
            {
                "title": "Morning wrap",
                "publishedAt": stamp,
                "source": {"name": "Reuters"},
                "url": "https://www.reuters.com/markets/morning-wrap",
                "description": "Fed warning lifts yields",
            },
            {
                "title": "Stocks move forward",
                "publishedAt": stamp,
                "source": {"name": "Reuters"},
                "url": "https://www.reuters.com/markets/stocks-move-forward-api",
                "description": None,
            },
        ]
    }
    from app.ingest import newsapi

    seen = _http_client(monkeypatch, newsapi, body, "newsapi.org")
    inserted = newsapi.ingest(lookback_hours=48)
    assert seen == ["newsapi.org"]
    assert inserted == 2
    stored = _stored()
    assert stored["Morning wrap"] == "monetary_policy"
    assert stored["Stocks move forward"] == "other"

    from app.storage.repository import query_headlines

    rows = {h.title: h for h in query_headlines(limit=10)}
    assert rows["Morning wrap"].summary == "Fed warning lifts yields"
    assert rows["Morning wrap"].tier == CredibilityTier.TIER_1
    assert rows["Stocks move forward"].source == "Reuters"


def _defined_risk_trade() -> TradeIdea:
    expiration = date(2026, 12, 18)
    return TradeIdea(
        kind=TradeKind.DEFINED_RISK_SPREAD,
        name="probe",
        root="ES",
        underlying_symbol="ESZ6",
        direction="bearish",
        structure=SpreadStructure.BEAR_PUT_SPREAD,
        expiration=expiration,
        legs=[
            TradeLeg(
                action="BUY", quantity=1, option_type=OptionType.PUT, strike=100,
                expiration=expiration, premium=2.0, iv=0.2, delta=-0.4, gamma=0.01,
                theta=-0.02, vega=0.1,
            ),
            TradeLeg(
                action="SELL", quantity=1, option_type=OptionType.PUT, strike=95,
                expiration=expiration, premium=0.5, iv=0.2, delta=-0.2, gamma=0.01,
                theta=-0.01, vega=0.05,
            ),
        ],
        entry_debit_credit=1.5,
        max_loss=150,
        max_profit=350,
        breakeven=[98.5],
        rr_ratio=350 / 150,
        bid_ask_pct_worst=0.01,
        min_volume=100,
        min_open_interest=100,
        catalyst="probe",
        causal_chain="probe",
        why_this_structure="probe",
        what_kills_thesis="probe",
        invalidation="probe",
        stop_logic="probe",
        profit_taking_logic="probe",
    )


@pytest.mark.parametrize(
    ("title", "channel", "regime_value"),
    [
        ("Stocks move forward", "other", "no_signal"),
        ("Fed warning lifts yields", "monetary_policy", "policy_mistake"),
    ],
)
def test_false_war_story_does_not_become_the_days_geopolitical_cluster(
    monkeypatch, tmp_path, title, channel, regime_value,
):
    _configure(monkeypatch, tmp_path, ANTHROPIC_API_KEY="test-placeholder")
    _install_reuters_rss(monkeypatch, [title])
    from app.data.llm_client import LLMResponse
    from app.ingest import rss
    from app.models.macro_signal import Regime
    from app.reports.markdown_renderer import render_brief
    from app.reports.trade_report import TradeBrief

    assert rss.ingest(lookback_hours=24) == 1

    captured: dict[str, str] = {}

    def capture_grok(self, system, user, **kwargs):
        captured["grok_user"] = user
        return LLMResponse(text="{}", model="grok-test")

    def capture_opus(self, system, user):
        captured["opus_user"] = user
        verdict = {
            "decision": "accept",
            "news_check": "ok",
            "trade_theory_check": "ok",
            "risk_reward_check": "ok",
            "option_strategy_check": "ok",
            "issues": [],
            "revisions_suggested": [],
            "confidence": 0.5,
        }
        return LLMResponse(text=json.dumps(verdict), model="opus-test")

    monkeypatch.setattr("app.analysis.causal_engine.GrokClient.chat", capture_grok)
    monkeypatch.setattr("app.analysis.trade_selector.OpusValidator.critique", capture_opus)

    from app.analysis.trade_selector import SelectorOutput, SlotResult, _validate_with_opus
    from app.models.trade_idea import NoTradeReason

    headlines, clusters, regime, run_causal = _pipeline()
    assert [h.title for h in headlines] == [title]
    assert len(clusters) == 1
    assert clusters[0].channel == channel
    assert clusters[0].vol_potential == (0.75 if channel == "geopolitical_risk" else 0.4)
    assert regime.regime == Regime(regime_value)
    assert regime.regime != Regime.GEOPOLITICAL_SHOCK

    run_causal(regime, clusters, chain_snapshots=[], market_tape={})
    grok_payload = json.loads(captured["grok_user"].removeprefix("INPUT:\n"))
    assert grok_payload["clusters"][0]["channel"] == channel
    assert grok_payload["clusters"][0]["headlines"][0]["title"] == title
    assert grok_payload["regime"] == regime_value

    _validate_with_opus(_defined_risk_trade(), clusters)
    opus_payload = json.loads(captured["opus_user"])
    assert opus_payload["headline_corpus"][0]["channel"] == channel
    assert opus_payload["headline_corpus"][0]["headlines"][0]["title"] == title

    brief = TradeBrief(
        generated_at=datetime.now(UTC),
        headlines=headlines,
        clusters=clusters,
        signals=[],
        regime=regime,
        persona_top=[],
        selector=SelectorOutput(
            spread=SlotResult(trade=None, no_trade_reason=NoTradeReason.REGIME_NO_SIGNAL, detail=""),
            yolo=SlotResult(trade=None, no_trade_reason=NoTradeReason.REGIME_NO_SIGNAL, detail=""),
            rejected=[],
            convergence=[],
            dissent=[],
            executive_read=[],
            regime_explanation=regime.explanation,
            model_primary="grok-test",
            model_validator="opus-test",
        ),
    )
    rendered = render_brief(brief)
    assert f"Channel: {channel}" in rendered
    assert "Channel: geopolitical_risk" not in rendered
    assert "geopolitical_shock" not in rendered
