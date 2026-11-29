"""Unknown outlets must not inherit a wire or agency tier from a name fragment.

NewsAPI stores ``articles[].source.name`` with no domain allowlist. GDELT's
``domain:`` operator returns every host that ends with the given suffix, and
ingest then tiers that host with the same kind of suffix test. Tier 1 and
tier 2 skip the macro-keyword gate and multiply cluster weight.

These tests fail while that behavior is present. They pass once an unknown
publisher or host stays at tier 3 or tier 4, still has to clear the keyword
gate, and cannot outrank an exact wire or a registrable official domain.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import httpx
import pytest

from app.models.headline import CredibilityTier

# Display names that merely contain a trusted token. None of these is the
# publisher the token names.
_NEWSAPI_SPOOFS = (
    "Mom and Pop Reuters Blog",
    "Daily REUTERS Fan",
    "County Treasury Gossip",
    "Bls Fan Blog",
    "Bea's Market Notes",
    "Aleia Capital Blog",
    "Not the Federal Reserve",
    "Associated Pressroom Club",
    "Clone of the AP desk",
    "Financial Times Square Blog",
    "Wall Street Journal Club",
    "Bloombergian Rumors",
    "Nikkei-style Notes",
    "My Politico Parody",
    "The Economist Wannabe",
)

# Full publisher names the ingest lists already treat as official or social.
_EXACT_TIERS = {
    "Reuters": CredibilityTier.TIER_1,
    "REUTERS": CredibilityTier.TIER_1,
    "Associated Press": CredibilityTier.TIER_1,
    "Federal Reserve": CredibilityTier.TIER_1,
    "U.S. Treasury": CredibilityTier.TIER_1,
    "BLS": CredibilityTier.TIER_1,
    "BEA": CredibilityTier.TIER_1,
    "EIA": CredibilityTier.TIER_1,
    "Bloomberg": CredibilityTier.TIER_2,
    "The Economist": CredibilityTier.TIER_2,
    "Reddit": CredibilityTier.TIER_4,
}

_EXACT_URLS = {
    "Reuters": "https://www.reuters.com/world/control-reuters",
    "REUTERS": "https://www.reuters.com/world/control-reuters-upper",
    "Associated Press": "https://apnews.com/article/control-ap",
    "Federal Reserve": "https://www.federalreserve.gov/newsevents/control-fed",
    "U.S. Treasury": "https://home.treasury.gov/news/control-treasury",
    "BLS": "https://www.bls.gov/news/control-bls",
    "BEA": "https://www.bea.gov/news/control-bea",
    "EIA": "https://www.eia.gov/todayinenergy/control-eia",
    "Bloomberg": "https://www.bloomberg.com/news/control-bloomberg",
    "The Economist": "https://www.economist.com/finance/control-economist",
    "Reddit": "https://www.reddit.com/r/control/comments/1",
}

# Hosts that only *end with* a trusted domain, the match GDELT's domain:
# operator documents (domain:un.org also returns catholicsun.org).
_GDELT_SUFFIX_SPOOFS = (
    "notreuters.com",
    "evilreuters.com",
    "notapnews.com",
    "notft.com",
    "notwsj.com",
    "notbloomberg.com",
    "fakenikkei.com",
    "notpolitico.com",
    "noteconomist.com",
)

_GDELT_EXACT_TIERS = {
    "reuters.com": CredibilityTier.TIER_1,
    "www.reuters.com": CredibilityTier.TIER_1,
    "uk.reuters.com": CredibilityTier.TIER_1,
    "apnews.com": CredibilityTier.TIER_1,
    "www.ft.com": CredibilityTier.TIER_2,
    "ft.com": CredibilityTier.TIER_2,
    "wsj.com": CredibilityTier.TIER_2,
    "www.bloomberg.com": CredibilityTier.TIER_2,
    "bloomberg.com": CredibilityTier.TIER_2,
    "nikkei.com": CredibilityTier.TIER_2,
    "politico.com": CredibilityTier.TIER_2,
    "economist.com": CredibilityTier.TIER_2,
}

_MACRO_TITLE = "Federal Reserve signals a rate hike this week"
_NON_MACRO = (
    ("Parade route posted for Saturday", "Bring a jacket and comfortable shoes."),
    ("Library board picks a new chair", "The vote was unanimous."),
    ("High school band rehearses outdoors", "The concert is free."),
)


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _prepare(monkeypatch, db_path) -> None:
    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("NEWSAPI_KEY", "placeholder")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("GDELT_ENABLED", "true")
    monkeypatch.setenv("DB_PATH", str(db_path))
    from app.config import reload_settings
    from app.data.cache import reset_cache
    from app.storage.migrations import init_schema

    reload_settings()
    reset_cache()
    init_schema()


def _install_client(monkeypatch, module, payload: dict) -> list[dict]:
    calls: list[dict] = []

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None, headers=None):
            calls.append({"url": url, "params": params or {}})
            request = httpx.Request("GET", url)
            return httpx.Response(200, json=payload, request=request)

    monkeypatch.setattr(module.httpx, "Client", _Client)
    return calls


def _newsapi_article(source: str, url: str, title: str, description: str | None) -> dict:
    return {
        "source": {"id": None, "name": source},
        "author": "desk",
        "title": title,
        "description": description,
        "url": url,
        "urlToImage": None,
        "publishedAt": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "content": "Federal Reserve mention lives only in the body field.",
    }


def _gdelt_article(domain: str, url: str, title: str) -> dict:
    return {
        "url": url,
        "title": title,
        "seendate": _now().strftime("%Y%m%dT%H%M%SZ"),
        "domain": domain,
        "sourcecountry": "US",
    }


def _ingest_newsapi(monkeypatch, db_path, articles: list[dict]) -> list:
    import app.ingest.newsapi as newsapi
    from app.data.news_ingest import fetch_recent_headlines

    _prepare(monkeypatch, db_path)
    calls = _install_client(monkeypatch, newsapi, {"status": "ok", "articles": articles})
    added = newsapi.ingest(lookback_hours=24)
    assert calls and calls[0]["url"] == "https://newsapi.org/v2/everything"
    assert added == len(articles)
    return fetch_recent_headlines(lookback_hours=48, fresh=True, live=False)


def _ingest_gdelt(monkeypatch, db_path, articles: list[dict]) -> list:
    import app.ingest.gdelt as gdelt
    from app.data.news_ingest import fetch_recent_headlines

    _prepare(monkeypatch, db_path)
    calls = _install_client(monkeypatch, gdelt, {"articles": articles})
    added = gdelt.ingest(lookback_hours=24)
    assert calls and calls[0]["url"] == "https://api.gdeltproject.org/api/v2/doc/doc"
    assert added == len(articles)
    return fetch_recent_headlines(lookback_hours=48, fresh=True, live=False)


def _scored(headlines):
    from app.analysis.headline_classifier import cluster_by_channel, dedupe, score_clusters
    from app.analysis.regime_detector import detect_regime

    kept = dedupe(headlines)
    clusters = score_clusters(cluster_by_channel(kept))
    regime = detect_regime(clusters, [])
    return kept, clusters, regime


def _brief_text(headlines, clusters, regime) -> str:
    from app.analysis.persona_weights import top_personas
    from app.analysis.trade_selector import SelectorOutput, SlotResult
    from app.models.trade_idea import NoTradeReason
    from app.reports.markdown_renderer import render_brief
    from app.reports.trade_report import TradeBrief

    empty = SlotResult(
        trade=None, no_trade_reason=NoTradeReason.REGIME_NO_SIGNAL, detail="probe"
    )
    brief = TradeBrief(
        generated_at=_now(),
        headlines=headlines,
        clusters=clusters,
        signals=[],
        regime=regime,
        persona_top=top_personas(regime.regime, n=4),
        selector=SelectorOutput(
            spread=empty,
            yolo=empty,
            rejected=[],
            convergence=[],
            dissent=[],
            executive_read=[],
            regime_explanation=regime.explanation,
            model_primary="stub",
            model_validator="stub",
        ),
    )
    return render_brief(brief)


def _capture_prompts(monkeypatch, clusters, regime) -> tuple[dict, dict]:
    from app.analysis.causal_engine import run_causal_engine
    from app.analysis.trade_selector import _validate_with_opus
    from app.data.llm_client import LLMResponse
    from app.models.option_contract import OptionType
    from app.models.trade_idea import SpreadStructure, TradeIdea, TradeKind, TradeLeg

    causal: dict = {}
    opus: dict = {}

    class _Grok:
        def __init__(self, settings):
            pass

        def chat(self, system, user, response_format_json=False, max_tokens=4000):
            causal["user"] = user
            return LLMResponse(text="{}", model="stub")

    class _Opus:
        def __init__(self, settings):
            pass

        def critique(self, system, user):
            opus["user"] = user
            return LLMResponse(
                text=json.dumps({
                    "decision": "reject",
                    "news_check": "n",
                    "trade_theory_check": "t",
                    "risk_reward_check": "r",
                    "option_strategy_check": "o",
                    "issues": [],
                    "revisions_suggested": [],
                    "confidence": 0.1,
                }),
                model="stub",
            )

    monkeypatch.setattr("app.analysis.causal_engine.GrokClient", _Grok)
    monkeypatch.setattr("app.analysis.trade_selector.OpusValidator", _Opus)

    run_causal_engine(regime, clusters, [], {})
    exp = date(2026, 6, 20)
    trade = TradeIdea(
        kind=TradeKind.DEFINED_RISK_SPREAD,
        name="probe",
        root="ZN",
        underlying_symbol="ZNM6",
        direction="bearish",
        structure=SpreadStructure.BEAR_PUT_SPREAD,
        expiration=exp,
        legs=[
            TradeLeg(
                action="BUY", quantity=1, option_type=OptionType.PUT, strike=110.0,
                expiration=exp, premium=0.49, iv=0.07, delta=-0.49,
                gamma=0.21, theta=-0.005, vega=0.1,
            ),
            TradeLeg(
                action="SELL", quantity=1, option_type=OptionType.PUT, strike=108.5,
                expiration=exp, premium=0.12, iv=0.07, delta=-0.18,
                gamma=0.10, theta=-0.0028, vega=0.07,
            ),
        ],
        entry_debit_credit=0.37,
        max_loss=370.0,
        max_profit=1130.0,
        breakeven=[109.63],
        rr_ratio=3.05,
        bid_ask_pct_worst=0.02,
        min_volume=200,
        min_open_interest=2000,
        catalyst="x",
        causal_chain="x",
        why_this_structure="x",
        what_kills_thesis="x",
        invalidation="x",
        stop_logic="x",
        profit_taking_logic="x",
    )
    _validate_with_opus(trade, clusters)
    assert "user" in causal and "user" in opus
    return causal, opus


def _assert_unknown(tier: CredibilityTier) -> None:
    assert tier in (CredibilityTier.TIER_3, CredibilityTier.TIER_4)


def _by_source(headlines):
    return {h.source: h for h in headlines}


def test_newsapi_substring_names_stay_unknown_while_exact_publishers_keep_tier(monkeypatch, tmp_path):
    articles = []
    for i, name in enumerate(_NEWSAPI_SPOOFS):
        articles.append(_newsapi_article(
            name,
            f"https://spoof-{i}.example/story",
            f"{_MACRO_TITLE} ({i})",
            "A local desk wrote this up.",
        ))
    # Neutral name on a host that only ends with a wire domain. Tier has to
    # follow the registrable domain, not "the host string ends with reuters.com".
    articles.append(_newsapi_article(
        "Saturday Parade Gazette",
        "https://notreuters.com/story",
        f"{_MACRO_TITLE} (host suffix)",
        "A local desk wrote this up.",
    ))
    for name, url in _EXACT_URLS.items():
        articles.append(_newsapi_article(name, url, f"{_MACRO_TITLE} ({name})", "Official desk."))

    found = _by_source(_ingest_newsapi(monkeypatch, tmp_path / "news.db", articles))

    for name in _NEWSAPI_SPOOFS:
        assert name in found, name
        _assert_unknown(found[name].tier)
    _assert_unknown(found["Saturday Parade Gazette"].tier)
    for name, tier in _EXACT_TIERS.items():
        assert found[name].tier == tier


def test_newsapi_unknown_names_do_not_skip_the_keyword_gate(monkeypatch, tmp_path):
    from app.data.news_ingest import _MACRO_KEYWORDS

    articles = []
    names = ("County Treasury Gossip", "Bloombergian Rumors", "Mom and Pop Reuters Blog")
    for i, name in enumerate(names):
        title, summary = _NON_MACRO[i]
        blob = f"{title} {summary}".lower()
        assert not any(kw in blob for kw in _MACRO_KEYWORDS)
        articles.append(_newsapi_article(
            name, f"https://quiet-{i}.example/story", title, summary,
        ))

    found = _ingest_newsapi(monkeypatch, tmp_path / "quiet.db", articles)
    assert found == []


@pytest.mark.parametrize("source", [
    "County Treasury Gossip",
    "Mom and Pop Reuters Blog",
    "Bloombergian Rumors",
    "The Economist Wannabe",
])
def test_spoofed_newsapi_publisher_cannot_set_regime_or_prompt_tier(monkeypatch, tmp_path, source):
    from app.models.macro_signal import Regime

    spoof_rows = _ingest_newsapi(monkeypatch, tmp_path / "spoof.db", [
        _newsapi_article(source, "https://spoof.example/story", _MACRO_TITLE, "Local writeup."),
    ])
    kept, clusters, regime = _scored(spoof_rows)
    assert len(kept) == 1
    _assert_unknown(kept[0].tier)
    assert regime.regime == Regime.NO_SIGNAL
    assert clusters[0].composite_score < 0.4

    text = _brief_text(kept, clusters, regime)
    assert f"{source} (tier_1)" not in text
    assert f"{source} (tier_2)" not in text
    assert f"{source} ({kept[0].tier.value})" in text
    assert "**no_signal**" in text

    causal, opus = _capture_prompts(monkeypatch, clusters, regime)
    payload = json.loads(causal["user"].split("INPUT:\n", 1)[1])
    assert payload["regime"] == "no_signal"
    assert payload["clusters"][0]["best_tier"] == kept[0].tier.value
    assert payload["clusters"][0]["headlines"][0]["tier"] == kept[0].tier.value
    assert payload["clusters"][0]["headlines"][0]["source"] == source

    corpus = json.loads(opus["user"])["headline_corpus"]
    echoed = corpus[0]["headlines"][0]
    assert echoed["source"] == source
    assert echoed["tier"] == kept[0].tier.value

    official_rows = _ingest_newsapi(monkeypatch, tmp_path / "wire.db", [
        _newsapi_article("Reuters", "https://www.reuters.com/world/control", _MACRO_TITLE, "Wire."),
    ])
    official_kept, official_clusters, official_regime = _scored(official_rows)
    assert official_kept[0].tier == CredibilityTier.TIER_1
    assert official_regime.regime != Regime.NO_SIGNAL
    assert clusters[0].composite_score < official_clusters[0].composite_score


def test_gdelt_suffix_domains_stay_unknown_while_registrable_domains_keep_tier(monkeypatch, tmp_path):
    articles = []
    for i, domain in enumerate(_GDELT_SUFFIX_SPOOFS):
        articles.append(_gdelt_article(
            domain, f"https://{domain}/story-{i}", f"{_MACRO_TITLE} ({domain})",
        ))
    # A label that contains the wire name but whose registrable domain does not.
    articles.append(_gdelt_article(
        "reuters.com.attacker.example",
        "https://reuters.com.attacker.example/story",
        f"{_MACRO_TITLE} (nested)",
    ))
    for domain in _GDELT_EXACT_TIERS:
        articles.append(_gdelt_article(
            domain, f"https://{domain}/control", f"{_MACRO_TITLE} ({domain})",
        ))

    found = _by_source(_ingest_gdelt(monkeypatch, tmp_path / "gdelt.db", articles))
    for domain in _GDELT_SUFFIX_SPOOFS:
        assert domain in found
        _assert_unknown(found[domain].tier)
    _assert_unknown(found["reuters.com.attacker.example"].tier)
    for domain, tier in _GDELT_EXACT_TIERS.items():
        assert found[domain].tier == tier


def test_gdelt_suffix_domain_does_not_skip_keyword_gate_or_set_regime(monkeypatch, tmp_path):
    from app.data.news_ingest import _MACRO_KEYWORDS
    from app.models.macro_signal import Regime

    title, summary = _NON_MACRO[0]
    assert not any(kw in title.lower() for kw in _MACRO_KEYWORDS)
    quiet = _ingest_gdelt(monkeypatch, tmp_path / "gdelt-quiet.db", [
        _gdelt_article("notreuters.com", "https://notreuters.com/quiet", title),
        _gdelt_article("notbloomberg.com", "https://notbloomberg.com/quiet", _NON_MACRO[1][0]),
    ])
    assert quiet == []

    rows = _ingest_gdelt(monkeypatch, tmp_path / "gdelt-loud.db", [
        _gdelt_article("notreuters.com", "https://notreuters.com/loud", _MACRO_TITLE),
    ])
    kept, clusters, regime = _scored(rows)
    assert len(kept) == 1
    _assert_unknown(kept[0].tier)
    assert kept[0].source == "notreuters.com"
    assert regime.regime == Regime.NO_SIGNAL
    assert clusters[0].composite_score < 0.4

    text = _brief_text(kept, clusters, regime)
    assert "notreuters.com (tier_1)" not in text
    assert "notreuters.com (tier_2)" not in text
    assert f"notreuters.com ({kept[0].tier.value})" in text

    causal, opus = _capture_prompts(monkeypatch, clusters, regime)
    payload = json.loads(causal["user"].split("INPUT:\n", 1)[1])
    assert payload["regime"] == "no_signal"
    assert payload["clusters"][0]["headlines"][0]["tier"] == kept[0].tier.value
    echoed = json.loads(opus["user"])["headline_corpus"][0]["headlines"][0]
    assert echoed["source"] == "notreuters.com"
    assert echoed["tier"] == kept[0].tier.value

    official = _ingest_gdelt(monkeypatch, tmp_path / "gdelt-wire.db", [
        _gdelt_article("www.reuters.com", "https://www.reuters.com/world/control", _MACRO_TITLE),
    ])
    official_kept, official_clusters, official_regime = _scored(official)
    assert official_kept[0].tier == CredibilityTier.TIER_1
    assert official_regime.regime != Regime.NO_SIGNAL
    assert clusters[0].composite_score < official_clusters[0].composite_score


def test_infer_tier_does_not_promote_a_name_that_only_contains_a_token():
    from app.analysis.headline_classifier import infer_tier

    spoofs = _NEWSAPI_SPOOFS + (
        "The Fed Whisperer Blog",
        "Soft Landing Daily",
        "left field notes",
        "WSJ Fan Club",
        "ECB Watchers Club",
        "FOMC Rumors Blog",
        "Boeing Weekly",
        "IMF Monthly Digest Extra",
        "World Bank Notes Extra",
    )
    for name in spoofs:
        _assert_unknown(infer_tier(name))

    assert infer_tier("Reuters") == CredibilityTier.TIER_1
    assert infer_tier("Federal Reserve") == CredibilityTier.TIER_1
    assert infer_tier("U.S. Treasury") == CredibilityTier.TIER_1
    assert infer_tier("Associated Press") == CredibilityTier.TIER_1
    assert infer_tier("Bloomberg") == CredibilityTier.TIER_2
    assert infer_tier("Reddit") == CredibilityTier.TIER_4
