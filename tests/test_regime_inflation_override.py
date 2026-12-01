"""Inflation-scare label must not override a heavier macro bucket.

Wire stories the product already polls (GDELT tier assignment for reuters.com,
stored and classified by the headline warehouse) are clustered and scored, then
run through regime detection, persona weights, the primary-model payload, and
the brief.

These tests fail while an inflation cluster and a policy cluster can each clear
an absolute 0.30 score and force an inflation-scare label, persona set, model
regime, and brief even when growth, policy, volatility, or geopolitics holds
the largest share of macro weight (at least 30 percent).
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime

import pytest

from app.analysis.persona_weights import top_personas, weight_personas
from app.analysis.regime_detector import _BUCKETS
from app.config import reload_settings
from app.data.cache import reset_cache
from app.data.llm_client import LLMResponse
from app.ingest.gdelt import _tier_from_domain
from app.models.headline import CredibilityTier
from app.models.macro_signal import Regime
from app.reports.html_renderer import render_brief_html
from app.reports.markdown_renderer import render_brief
from app.reports.trade_report import generate_trade_brief
from app.storage.migrations import init_schema
from app.storage.repository import upsert_headlines, upsert_macro_signals

INFLATION = "April core inflation CPI rises"
POLICY = "FOMC holds interest rate as Federal Reserve weighs rate decision"
ENERGY = "OPEC crude oil price and WTI spike"
GROWTH = "Payrolls miss and unemployment rises with recession risk"
CHINA = "China PMI and Chinese economy slow"
VOL_A = "MOVE index implied vol and convexity surge"
VOL_B = "Skew and gamma exposure lift the VIX"
CREDIT = [
    "Credit spread widens and high yield default risk rises",
    "Junk bond downgrade and loan loss fears hit investment grade",
    "Commercial real estate spreads widen after a downgrade",
    "High yield default cycle and credit spread stress",
    "Loan loss and junk bond spreads widen on bank stress",
]
GEO = [
    "Missile strike in Ukraine raises war risk",
    "Houthi attack in the Red Sea after a missile strike",
    "Taiwan war fears after a missile strike",
]

_INFLATION_DOMINANT_EXPLANATION = "inflation/energy cluster dominant"


def _prepare(monkeypatch: pytest.MonkeyPatch, tmp_path, titles: list[str], signals: list[dict]):
    db_path = tmp_path / "regime.db"
    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("GDELT_ENABLED", "false")
    reload_settings()
    reset_cache()
    init_schema()

    now = datetime.now(tz=UTC)
    domain = "reuters.com"
    tier = _tier_from_domain(domain)
    assert tier == CredibilityTier.TIER_1
    rows = []
    for i, title in enumerate(titles):
        rows.append({
            "title": title,
            "source": domain,
            "tier": tier,
            "published_at": now,
            "url": f"https://www.reuters.com/world/macro-{i}",
            "country": "US",
        })
    inserted = upsert_headlines(rows, "gdelt")
    assert inserted == len(titles)
    if signals:
        upsert_macro_signals([
            {
                "series_id": s["series_id"],
                "label": s["series_id"],
                "value": s["value"],
                "as_of": now,
                "units": None,
            }
            for s in signals
        ])

    captured: dict = {}

    def chat(self, system, user, *, response_format_json=False, max_tokens=4000):
        captured["system"] = system
        captured["user"] = user
        return LLMResponse(
            text=json.dumps({
                "executive_read": ["stub"],
                "regime_explanation": "stub",
                "convergence": [],
                "dissent": [],
                "candidate_trades": [],
            }),
            model="grok-stub",
        )

    monkeypatch.setattr("app.analysis.causal_engine.GrokClient.chat", chat)
    brief = generate_trade_brief(lookback_hours=24, fresh=True, live=False)
    assert captured, "primary model was not called"
    payload = json.loads(captured["user"].removeprefix("INPUT:\n"))
    assert len(brief.headlines) == len(titles)
    return brief, payload


def _weights(brief) -> dict[str, float]:
    weights: dict[str, float] = defaultdict(float)
    for cluster in brief.clusters:
        weights[_BUCKETS.get(cluster.channel, "other")] += cluster.composite_score
    return dict(weights)


def _dominant(weights: dict[str, float]) -> tuple[str, float]:
    macro = {k: v for k, v in weights.items() if k != "other"}
    total = sum(macro.values())
    assert total > 0
    name = max(macro, key=macro.__getitem__)
    return name, macro[name] / total


def _assert_window(brief, *, dominant: str, inflation_at_least: float = 0.30, policy_at_least: float = 0.30):
    weights = _weights(brief)
    name, share = _dominant(weights)
    assert name == dominant, weights
    assert share >= 0.30, (name, share, weights)
    assert weights.get("inflation", 0.0) >= inflation_at_least, weights
    assert weights.get("policy", 0.0) >= policy_at_least, weights
    assert weights[dominant] > weights.get("inflation", 0.0) or dominant == "inflation"
    return weights


def _assert_reaches_model_and_brief(brief, payload, *, regime: Regime):
    """The detector label is what the brief prints and what the primary model is given."""
    assert brief.regime.regime == regime
    assert payload["regime"] == regime.value
    assert payload["regime_explanation"] == brief.regime.explanation
    assert payload["persona_weights"] == weight_personas(regime)
    assert brief.regime.persona_weights == weight_personas(regime)
    assert brief.persona_top == top_personas(regime, n=4)
    md = render_brief(brief)
    html = render_brief_html(brief)
    assert f"**{regime.value}**" in md
    assert f"**{regime.value}**" in html
    if regime != Regime.INFLATION_SCARE:
        assert payload["persona_weights"] != weight_personas(Regime.INFLATION_SCARE)
        assert _INFLATION_DOMINANT_EXPLANATION not in brief.regime.explanation.lower()
        assert "**inflation_scare**" not in md
        assert "**inflation_scare**" not in html


def test_policy_share_is_not_relabeled_inflation_scare(monkeypatch, tmp_path):
    """One ordinary tier-1 CPI story and one ordinary tier-1 FOMC story.

    Policy weight is the largest share and is above 30 percent. A positive
    curve must keep the policy-mistake branch, not the inflation-scare set.
    """
    brief, payload = _prepare(
        monkeypatch, tmp_path, [INFLATION, POLICY],
        [{"series_id": "T10Y2Y", "value": 0.42}],
    )
    _assert_window(brief, dominant="policy")
    _assert_reaches_model_and_brief(brief, payload, regime=Regime.POLICY_MISTAKE)
    assert "policy" in brief.regime.explanation.lower()


def test_inverted_curve_policy_share_stays_liquidity_withdrawal(monkeypatch, tmp_path):
    brief, payload = _prepare(
        monkeypatch, tmp_path, [INFLATION, POLICY],
        [{"series_id": "T10Y2Y", "value": -0.35}],
    )
    _assert_window(brief, dominant="policy")
    _assert_reaches_model_and_brief(brief, payload, regime=Regime.LIQUIDITY_WITHDRAWAL)
    assert "policy" in brief.regime.explanation.lower()


def test_energy_story_does_not_turn_heavier_policy_into_inflation_scare(monkeypatch, tmp_path):
    """Oil shocks land in the inflation bucket. They must not override a heavier policy share."""
    brief, payload = _prepare(
        monkeypatch, tmp_path, [ENERGY, POLICY],
        [{"series_id": "T10Y2Y", "value": 0.42}],
    )
    weights = _assert_window(brief, dominant="policy")
    assert not any(c.channel == "inflation" for c in brief.clusters)
    assert any(c.channel == "energy_commodities" for c in brief.clusters)
    assert weights["inflation"] >= 0.30
    _assert_reaches_model_and_brief(brief, payload, regime=Regime.POLICY_MISTAKE)


def test_growth_share_is_not_relabeled_inflation_scare(monkeypatch, tmp_path):
    """Labor and China together are the heaviest bucket; one CPI and one FOMC story sit beside them.

    Growth scare still requires inflation weight under 0.30, so this window is
    not an inflation scare. The label is the growth branch when that predicate
    passes, otherwise conflicted, and the explanation names growth.
    """
    brief, payload = _prepare(
        monkeypatch, tmp_path, [GROWTH, CHINA, INFLATION, POLICY], [],
    )
    weights = _assert_window(brief, dominant="growth")
    assert weights["growth"] > weights["policy"]
    assert brief.regime.regime in {Regime.GROWTH_SCARE, Regime.CONFLICTED}
    assert "growth" in brief.regime.explanation.lower()
    _assert_reaches_model_and_brief(brief, payload, regime=brief.regime.regime)


def test_volatility_share_with_low_vix_is_not_relabeled_inflation_scare(monkeypatch, tmp_path):
    brief, payload = _prepare(
        monkeypatch, tmp_path, [VOL_A, VOL_B, INFLATION, POLICY],
        [{"series_id": "VIXCLS", "value": 14.0}],
    )
    _assert_window(brief, dominant="vol")
    vix = next(s for s in brief.signals if s.series_id == "VIXCLS")
    assert vix.value < 18
    _assert_reaches_model_and_brief(brief, payload, regime=Regime.RISK_ON_MELTUP)
    assert "vol" in brief.regime.explanation.lower()


def test_volatility_share_with_high_vix_is_not_relabeled_inflation_scare(monkeypatch, tmp_path):
    """The vol branch's low-VIX predicate fails, but the winning bucket is still vol."""
    brief, payload = _prepare(
        monkeypatch, tmp_path, [VOL_A, VOL_B, INFLATION, POLICY],
        [{"series_id": "VIXCLS", "value": 28.0}],
    )
    _assert_window(brief, dominant="vol")
    _assert_reaches_model_and_brief(brief, payload, regime=Regime.CONFLICTED)
    assert "vol" in brief.regime.explanation.lower()


def test_geo_share_is_not_relabeled_when_move_is_not_a_shock(monkeypatch, tmp_path):
    """Geo is heaviest, but MOVE is 80 so the shock predicate fails. Inflation must not take the label."""
    brief, payload = _prepare(
        monkeypatch, tmp_path, [*GEO, INFLATION, POLICY],
        [{"series_id": "MOVE", "value": 80.0}],
    )
    weights = _assert_window(brief, dominant="geo")
    assert weights["geo"] > 0.4
    move = next(s for s in brief.signals if s.series_id == "MOVE")
    assert move.value <= 100
    _assert_reaches_model_and_brief(brief, payload, regime=Regime.CONFLICTED)
    assert "geo" in brief.regime.explanation.lower()


def test_credit_share_stays_credit_stress(monkeypatch, tmp_path):
    """Credit is classified before the inflation combo. This window must stay credit stress."""
    brief, payload = _prepare(
        monkeypatch, tmp_path, [*CREDIT, INFLATION, POLICY], [],
    )
    _assert_window(brief, dominant="credit")
    _assert_reaches_model_and_brief(brief, payload, regime=Regime.CREDIT_STRESS)


def test_inflation_share_stays_inflation_scare(monkeypatch, tmp_path):
    """A window whose largest bucket is inflation is still an inflation scare."""
    brief, payload = _prepare(
        monkeypatch, tmp_path, [INFLATION, GROWTH], [],
    )
    weights = _weights(brief)
    name, share = _dominant(weights)
    assert name == "inflation", weights
    assert share >= 0.30
    assert weights.get("policy", 0.0) < 0.30
    _assert_reaches_model_and_brief(brief, payload, regime=Regime.INFLATION_SCARE)
