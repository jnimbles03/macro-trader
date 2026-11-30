"""Spec: a leading geopolitical cluster is a shock only when MOVE is present and above 100.

FRED ingest never stores a MOVE observation. Regime detection currently treats
that absence as elevated rates volatility and labels a geopolitical shock.
These tests fail until a missing MOVE observation stays a non-shock regime and
the explanation says the volatility input was unavailable.

A present MOVE observation above 100 must still be allowed to label a shock.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from app.analysis.headline_classifier import (
    classify_channel,
    cluster_by_channel,
    score_clusters,
)
from app.data.llm_client import GrokClient
from app.models.headline import CredibilityTier, Headline
from app.models.macro_signal import MacroSignal, Regime

_GEO_TITLE = "Missile strike hits Red Sea shipping lanes"
_OTHER_TITLE = "China PMI slips back into contraction"
_GEO_URL = "https://www.reuters.com/world/example-missile-strike"
_OTHER_URL = "https://www.reuters.com/world/example-china-pmi"


def _clusters() -> list:
    now = datetime.now(UTC)
    headlines = [
        Headline(
            title=_GEO_TITLE,
            source="Reuters",
            tier=CredibilityTier.TIER_1,
            published_at=now,
            url=_GEO_URL,
            summary="A missile strike disrupted Red Sea shipping.",
            category=classify_channel(_GEO_TITLE, "A missile strike disrupted Red Sea shipping."),
        ),
        Headline(
            title=_OTHER_TITLE,
            source="Reuters",
            tier=CredibilityTier.TIER_1,
            published_at=now,
            url=_OTHER_URL,
            summary="China PMI fell below 50.",
            category=classify_channel(_OTHER_TITLE, "China PMI fell below 50."),
        ),
    ]
    return score_clusters(cluster_by_channel(headlines))


def _tape(move: float | None) -> list[MacroSignal]:
    """Signals the FRED ingest list can actually write, plus an optional MOVE row."""
    now = datetime.now(UTC)
    values = {
        "DGS2": 4.2,
        "DGS10": 4.3,
        "DGS30": 4.5,
        "DFF": 4.1,
        "T10Y2Y": 0.1,
        "T10Y3M": 0.2,
        "DTWEXBGS": 121.0,
        "VIXCLS": 16.0,
    }
    if move is not None:
        values["MOVE"] = move
    return [
        MacroSignal(series_id=sid, label=sid, value=val, as_of=now, units="index")
        for sid, val in values.items()
    ]


def _assert_leading_geo(clusters) -> None:
    by_channel = {c.channel: c for c in clusters}
    geo = by_channel["geopolitical_risk"]
    other = by_channel["china"]
    # One tier-1 geopolitical headline scores about 0.50: above the 0.4
    # shock weight and above the no-signal floor, and it leads the day.
    assert geo.best_tier == CredibilityTier.TIER_1
    assert geo.composite_score == pytest.approx(0.5035, abs=1e-4)
    assert geo.composite_score > 0.4
    assert other.composite_score > 0.4
    assert geo.composite_score > other.composite_score


def test_classifier_maps_wire_headlines_onto_the_shock_buckets():
    assert classify_channel(_GEO_TITLE, "A missile strike disrupted Red Sea shipping.") == "geopolitical_risk"
    assert classify_channel(_OTHER_TITLE, "China PMI fell below 50.") == "china"
    _assert_leading_geo(_clusters())


def test_missing_move_does_not_label_shock_or_claim_elevated_rates_vol():
    from app.analysis.regime_detector import detect_regime

    clusters = _clusters()
    _assert_leading_geo(clusters)
    assessment = detect_regime(clusters, _tape(move=None))

    assert assessment.regime != Regime.GEOPOLITICAL_SHOCK
    explanation = assessment.explanation.lower()
    assert "volatility" in explanation
    assert "unavailable" in explanation
    assert "elevated rates vol" not in explanation


def test_present_move_above_100_still_labels_geopolitical_shock():
    from app.analysis.regime_detector import detect_regime

    clusters = _clusters()
    _assert_leading_geo(clusters)
    assessment = detect_regime(clusters, _tape(move=100.01))
    assert assessment.regime == Regime.GEOPOLITICAL_SHOCK


def test_present_move_at_threshold_does_not_label_geopolitical_shock():
    from app.analysis.regime_detector import detect_regime

    assessment = detect_regime(_clusters(), _tape(move=100.0))
    assert assessment.regime != Regime.GEOPOLITICAL_SHOCK


def test_ingested_reuters_lead_without_move_does_not_ask_for_a_shock_posture(tmp_path, monkeypatch):
    """Warehouse path: Reuters RSS row in, FRED series list in, brief out.

    The HTTP fetch is replaced with the same bytes feedparser would parse.
    The FRED client returns observations only for series the ingest loop asks
    for; an unknown series, including MOVE, comes back empty the way a failed
    FRED lookup does. No live model call is made.
    """
    monkeypatch.setenv("DB_PATH", str(tmp_path / "scout.db"))
    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("PAPER_MODE", "true")
    monkeypatch.setenv("FRED_API_KEY", "test-fred-key")
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("NEWSAPI_KEY", "")
    monkeypatch.setenv("GDELT_ENABLED", "false")

    from app.config import reload_settings
    from app.data.cache import reset_cache

    reload_settings()
    reset_cache()

    from app.ingest import fred, rss
    from app.reports.markdown_renderer import render_brief
    from app.reports.trade_report import generate_trade_brief
    from app.storage.migrations import init_schema
    from app.storage.repository import latest_macro_signals

    init_schema()

    reuters = next(item for item in rss._FEEDS if "reuters.com" in item[0])
    assert reuters[1] == CredibilityTier.TIER_1
    assert "MOVE" not in {series_id for series_id, _label, _units in fred._SERIES}

    feed_path = tmp_path / "reuters-business.xml"
    feed_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <title>Reuters Business</title>
          <item>
            <title>Missile strike hits Red Sea shipping lanes</title>
            <link>https://www.reuters.com/world/example-missile-strike</link>
            <pubDate>Mon, 30 Nov 2026 16:00:00 GMT</pubDate>
            <description>A missile strike disrupted Red Sea shipping.</description>
          </item>
          <item>
            <title>China PMI slips back into contraction</title>
            <link>https://www.reuters.com/world/example-china-pmi</link>
            <pubDate>Mon, 30 Nov 2026 15:00:00 GMT</pubDate>
            <description>China PMI fell below 50.</description>
          </item>
        </channel></rss>
        """,
        encoding="utf-8",
    )
    monkeypatch.setattr(rss, "_FEEDS", [(str(feed_path), reuters[1])])

    asked: list[str] = []

    class _Response:
        def __init__(self, payload: dict):
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self._payload

    class _FredClient:
        def __init__(self, timeout: float = 15.0):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> bool:
            return False

        def get(self, url: str, params: dict | None = None):
            assert url == "https://api.stlouisfed.org/fred/series/observations"
            series_id = (params or {})["series_id"]
            asked.append(series_id)
            # Observations use the shape _fetch_series reads. MOVE is not a
            # series this client has, so a lookup returns no observation.
            known = {
                "DGS2": "4.20",
                "DGS10": "4.30",
                "DGS30": "4.50",
                "DFF": "4.10",
                "T10Y2Y": "0.10",
                "T10Y3M": "0.20",
                "DTWEXBGS": "121.0",
                "VIXCLS": "16.0",
            }
            value = known.get(series_id)
            if value is None:
                return _Response({"observations": []})
            return _Response({"observations": [{"date": "2026-11-28", "value": value}]})

    monkeypatch.setattr(fred.httpx, "Client", _FredClient)

    written = fred.ingest()
    assert written == len(fred._SERIES)
    stored = latest_macro_signals()
    stored_ids = {s.series_id for s in stored}
    assert stored_ids == {series_id for series_id, _label, _units in fred._SERIES}
    assert "MOVE" not in stored_ids
    assert "MOVE" not in asked

    added = rss.ingest(lookback_hours=48)
    assert added == 2

    captured: dict[str, str] = {}
    original_chat = GrokClient.chat

    def _record_chat(self, system, user, *args, **kwargs):
        captured["system"] = system
        captured["user"] = user
        return original_chat(self, system, user, *args, **kwargs)

    monkeypatch.setattr(GrokClient, "chat", _record_chat)

    brief = generate_trade_brief(lookback_hours=48, fresh=True)
    _assert_leading_geo(brief.clusters)
    assert {s.series_id for s in brief.signals} == stored_ids

    assert brief.regime.regime != Regime.GEOPOLITICAL_SHOCK
    explanation = brief.regime.explanation.lower()
    assert "volatility" in explanation
    assert "unavailable" in explanation
    assert "elevated rates vol" not in explanation

    # Crisis-convexity override is the geopolitical-shock lens (PTJ at 0.6).
    assert brief.regime.persona_weights.get("PTJ", 0) < 0.6

    rendered = render_brief(brief)
    assert "geopolitical_shock" not in rendered
    assert "elevated rates vol" not in rendered.lower()

    assert "no_signal" in captured["system"]
    payload = json.loads(captured["user"].removeprefix("INPUT:\n"))
    assert payload["regime"] == brief.regime.regime.value
    assert payload["regime"] != Regime.GEOPOLITICAL_SHOCK.value
    assert "unavailable" in payload["regime_explanation"].lower()
    assert "elevated rates vol" not in payload["regime_explanation"].lower()
