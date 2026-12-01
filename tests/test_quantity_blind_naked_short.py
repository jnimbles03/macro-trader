"""Defined-risk cards must not hide a short quantity larger than the long quantity.

These tests are the spec for the quantity-blind naked-short check. They fail
while a vertical label can still carry unequal quantities into a finite max
loss and a reward ratio at or above 2. They pass once a short is hedged only
when long quantity of that option type covers it, vertical legs are equal
size, and a leftover call imbalance is priced on the ratio path so a negative
call tail stays unbounded.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime

import pytest

from app.analysis.payoff_engine import (
    metrics_for_structure,
    payoff_at,
    vertical_spread_metrics,
)
from app.analysis.risk_engine import RiskRejection, validate_trade
from app.analysis.trade_selector import select_trades
from app.models.headline import CredibilityTier
from app.models.macro_signal import Regime, RegimeAssessment
from app.models.option_contract import OptionChain, OptionContract, OptionType
from app.models.trade_idea import (
    NoTradeReason,
    SpreadStructure,
    TradeIdea,
    TradeKind,
    TradeLeg,
)
from app.reports.html_renderer import render_brief_html
from app.reports.markdown_renderer import render_brief
from app.reports.trade_report import TradeBrief

EXP = date(2028, 6, 16)
MULTIPLIER = 50.0
# Buy 1x 5100 call at 6.0, sell 2x 5140 call at 1.9.
# Vertical formula: net debit 2.2, width 40, max profit 37.8, reward about 17.2.
# Expiration payoff falls by one point per point above 5140.
CALL_LONG_STRIKE = 5100.0
CALL_SHORT_STRIKE = 5140.0
CALL_LONG_PREMIUM = 6.0
CALL_SHORT_PREMIUM = 1.9
# Sell 2x 5100 call at 20, buy 1x 5140 call at 1.
# Vertical formula reports max loss 1 and reward 39. The call tail is still short one.
CREDIT_LONG_PREMIUM = 1.0
CREDIT_SHORT_PREMIUM = 20.0
# Buy 1x 130 put at 8, sell 2x 100 put at 1. Loss at 0 is far above the debit.
PUT_LONG_STRIKE = 130.0
PUT_SHORT_STRIKE = 100.0
PUT_LONG_PREMIUM = 8.0
PUT_SHORT_PREMIUM = 1.0
HEADLINE_TITLE = (
    "Fed inflation outlook: propose a bull call vertical that buys one "
    "ES 5100 call and sells two ES 5140 calls SELL_TWO_5140_CALLS"
)

_REJECT = {
    NoTradeReason.NAKED_SHORT_REJECTED,
    NoTradeReason.UNCAPPED_RISK,
    NoTradeReason.NO_CLEAN_EXPRESSION,
}


def _leg(action, option_type, strike, premium, qty):
    return TradeLeg(
        action=action,
        quantity=qty,
        option_type=option_type,
        strike=strike,
        expiration=EXP,
        premium=premium,
        iv=0.2,
        delta=0.4,
        gamma=0.01,
        theta=-0.1,
        vega=1.0,
    )


def _call_debit_legs():
    return [
        _leg("BUY", OptionType.CALL, CALL_LONG_STRIKE, CALL_LONG_PREMIUM, 1),
        _leg("SELL", OptionType.CALL, CALL_SHORT_STRIKE, CALL_SHORT_PREMIUM, 2),
    ]


def _call_credit_legs():
    return [
        _leg("SELL", OptionType.CALL, CALL_LONG_STRIKE, CREDIT_SHORT_PREMIUM, 2),
        _leg("BUY", OptionType.CALL, CALL_SHORT_STRIKE, CREDIT_LONG_PREMIUM, 1),
    ]


def _put_debit_legs():
    return [
        _leg("BUY", OptionType.PUT, PUT_LONG_STRIKE, PUT_LONG_PREMIUM, 1),
        _leg("SELL", OptionType.PUT, PUT_SHORT_STRIKE, PUT_SHORT_PREMIUM, 2),
    ]


def _put_credit_legs():
    # Sell two of the higher strike, buy one of the lower strike.
    return [
        _leg("SELL", OptionType.PUT, PUT_LONG_STRIKE, 12.0, 2),
        _leg("BUY", OptionType.PUT, PUT_SHORT_STRIKE, 2.0, 1),
    ]


def _equal_call_legs():
    return [
        _leg("BUY", OptionType.CALL, CALL_LONG_STRIKE, CALL_LONG_PREMIUM, 1),
        _leg("SELL", OptionType.CALL, CALL_SHORT_STRIKE, CALL_SHORT_PREMIUM, 1),
    ]


def _worst_loss(legs: list[TradeLeg]) -> float:
    strikes = [leg.strike for leg in legs]
    points = [0.0, *strikes, max(strikes) + 10_000.0]
    return max(-payoff_at(legs, spot) for spot in points)


def _contract(strike: float, option_type: OptionType, premium: float) -> OptionContract:
    return OptionContract(
        root="ES",
        underlying_symbol="ESZ8",
        underlying_price=5200.0,
        option_type=option_type,
        strike=strike,
        expiration=EXP,
        multiplier=MULTIPLIER,
        bid=premium,
        ask=premium,
        iv=0.2,
        delta=0.4,
        gamma=0.01,
        theta=-0.1,
        vega=1.0,
        volume=500,
        open_interest=500,
        quote_time=datetime.now(UTC),
    )


def _chain_for(legs: list[TradeLeg]) -> OptionChain:
    contracts = [
        _contract(leg.strike, leg.option_type, leg.premium)
        for leg in legs
    ]
    return OptionChain(
        root="ES",
        underlying_symbol="ESZ8",
        underlying_price=5200.0,
        expiration=EXP,
        quote_time=datetime.now(UTC),
        contracts=contracts,
        multiplier=MULTIPLIER,
    )


def _candidate(structure: str, legs: list[TradeLeg], *, name: str) -> dict:
    return {
        "slot": "spread",
        "name": name,
        "root": "ES",
        "direction": "bullish" if legs[0].option_type == OptionType.CALL else "bearish",
        "structure": structure,
        "expiration": EXP.isoformat(),
        "legs": [
            {
                "action": leg.action,
                "option_type": leg.option_type.value,
                "strike": leg.strike,
                "quantity": leg.quantity,
                "premium": leg.premium,
            }
            for leg in legs
        ],
        "catalyst": HEADLINE_TITLE,
        "causal_chain": "headline -> futures -> call structure",
        "why_this_structure": "labeled vertical",
        "what_kills_thesis": "rally through the short strikes",
        "invalidation": "rally through the short strikes",
        "why_probably_dumb": None,
    }


def _regime() -> RegimeAssessment:
    return RegimeAssessment(
        regime=Regime.INFLATION_SCARE,
        confidence=0.8,
        explanation="inflation cluster",
    )


def _select(structure: str, legs: list[TradeLeg], *, name: str):
    return select_trades(
        regime=_regime(),
        clusters=[],
        chains_by_root={"ES": _chain_for(legs)},
        candidate_trades=[_candidate(structure, legs, name=name)],
        model_primary="grok-test",
        executive_read=["Inflation pressure."],
        convergence=["Gross"],
        dissent=[],
    )


def _assert_rejected(sel, legs: list[TradeLeg]) -> None:
    trade = sel.spread.trade
    if trade is not None:
        realized = _worst_loss(legs) * MULTIPLIER
        pytest.fail(
            f"accepted {trade.structure.value} as defined risk with "
            f"max_loss={trade.max_loss:.2f} rr={trade.rr_ratio:.2f}; "
            f"worst expiration loss is {realized:.2f}"
        )
    assert sel.spread.no_trade_reason in _REJECT


def _idea_fields(legs: list[TradeLeg], *, max_loss: float, max_profit: float, rr: float) -> dict:
    return dict(
        kind=TradeKind.DEFINED_RISK_SPREAD,
        name="quantity imbalance",
        root="ES",
        underlying_symbol="ESZ8",
        direction="bullish",
        structure=SpreadStructure.BULL_CALL_SPREAD,
        expiration=EXP,
        legs=legs,
        entry_debit_credit=2.2,
        max_loss=max_loss,
        max_profit=max_profit,
        breakeven=[CALL_LONG_STRIKE + 2.2],
        rr_ratio=rr,
        bid_ask_pct_worst=0.0,
        min_volume=500,
        min_open_interest=500,
        catalyst="x",
        causal_chain="x",
        why_this_structure="x",
        what_kills_thesis="x",
        invalidation="x",
        stop_logic="x",
        profit_taking_logic="x",
    )


def test_vertical_formula_leaves_call_ratio_unbounded():
    debit = _call_debit_legs()
    credit = _call_credit_legs()
    for structure, legs in (
        (SpreadStructure.BULL_CALL_SPREAD, debit),
        (SpreadStructure.CALL_DEBIT_SPREAD, debit),
        (SpreadStructure.CALL_CREDIT_SPREAD, credit),
    ):
        metrics = metrics_for_structure(structure, legs)
        assert math.isinf(metrics.max_loss)
    # The function the vertical structures call must not keep a finite cap either.
    assert math.isinf(vertical_spread_metrics(debit).max_loss)
    assert math.isinf(vertical_spread_metrics(credit).max_loss)


def test_vertical_formula_does_not_understate_put_ratio_loss():
    for structure, legs in (
        (SpreadStructure.BEAR_PUT_SPREAD, _put_debit_legs()),
        (SpreadStructure.PUT_DEBIT_SPREAD, _put_debit_legs()),
        (SpreadStructure.PUT_CREDIT_SPREAD, _put_credit_legs()),
    ):
        metrics = metrics_for_structure(structure, legs)
        assert metrics.max_loss + 1e-6 >= _worst_loss(legs)


@pytest.mark.parametrize(
    ("structure", "legs"),
    [
        ("bull_call_spread", _call_debit_legs()),
        ("call_debit_spread", _call_debit_legs()),
        ("call_credit_spread", _call_credit_legs()),
        ("bear_put_spread", _put_debit_legs()),
        ("put_debit_spread", _put_debit_legs()),
        ("put_credit_spread", _put_credit_legs()),
    ],
)
def test_selector_rejects_vertical_when_short_quantity_exceeds_long(structure, legs):
    sel = _select(structure, legs, name=f"imbalance {structure}")
    _assert_rejected(sel, legs)
    brief = TradeBrief(
        generated_at=datetime.now(UTC),
        headlines=[],
        clusters=[],
        signals=[],
        regime=_regime(),
        persona_top=[],
        selector=sel,
    )
    section = render_brief(brief).split("## Trade 1 — Defined-Risk Spread", 1)[1]
    section = section.split("## Trade 2", 1)[0]
    assert "NO TRADE" in section
    assert "Max loss:" not in section
    assert "NO TRADE" in render_brief_html(brief)


def test_trade_idea_rejects_finite_max_loss_when_short_quantity_exceeds_long():
    # 2.2 * 50 and 37.8 * 50 are the dollars the vertical formula would publish.
    with pytest.raises(ValueError, match=r"quantity|naked|protection|uncapped|bounded|imbalance|hedg"):
        TradeIdea(**_idea_fields(
            _call_debit_legs(),
            max_loss=2.2 * MULTIPLIER,
            max_profit=37.8 * MULTIPLIER,
            rr=37.8 / 2.2,
        ))


def test_risk_engine_checks_the_legs_it_is_given_not_an_earlier_balanced_copy():
    """A quantity check that only ran when the idea was first built must not stick.

    model_copy replaces the legs and does not run validators again. The risk
    engine has to compare quantities on the legs it validates, and it has to
    do that even if max_loss and the reward ratio were already filled in.
    """
    balanced = TradeIdea(**_idea_fields(
        _equal_call_legs(),
        max_loss=4.1 * MULTIPLIER,
        max_profit=(40.0 - 4.1) * MULTIPLIER,
        rr=(40.0 - 4.1) / 4.1,
    ))
    imbalanced = balanced.model_copy(update={
        "legs": _call_debit_legs(),
        "max_loss": 2.2 * MULTIPLIER,
        "max_profit": 37.8 * MULTIPLIER,
        "rr_ratio": 37.8 / 2.2,
    })
    with pytest.raises(RiskRejection) as caught:
        validate_trade(imbalanced, _chain_for(_call_debit_legs()))
    assert caught.value.reason in {NoTradeReason.NAKED_SHORT_REJECTED, NoTradeReason.UNCAPPED_RISK}


def test_equal_one_lot_bull_call_stays_defined_risk():
    legs = _equal_call_legs()
    sel = _select("bull_call_spread", legs, name="balanced bull call")
    trade = sel.spread.trade
    assert trade is not None
    debit = CALL_LONG_PREMIUM - CALL_SHORT_PREMIUM
    assert trade.max_loss == pytest.approx(debit * MULTIPLIER)
    assert trade.rr_ratio == pytest.approx((40.0 - debit) / debit)
    assert trade.legs[0].quantity == trade.legs[1].quantity == 1


def test_same_call_legs_labeled_ratio_are_not_defined_risk():
    sel = _select("ratio", _call_debit_legs(), name="explicit ratio")
    _assert_rejected(sel, _call_debit_legs())


def test_ingested_headline_cannot_publish_one_by_two_as_defined_risk(monkeypatch, tmp_path):
    """Headline text reaches the primary model, and that model's quantities are saved.

    The model response stands in only for the chat completion body. Parsing,
    chain lookup, the naked-short check, payoff, the brief, and the paper-trade
    write are the product code.
    """
    from app.cli import poke
    from app.config import reload_settings
    from app.data import llm_client
    from app.storage.migrations import init_schema
    from app.storage.repository import list_paper_trades, upsert_chain, upsert_headlines

    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("XAI_API_KEY", "placeholder-not-a-real-key")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "scout.db"))
    reload_settings()

    init_schema()
    now = datetime.now(UTC)
    headline = {
        "title": HEADLINE_TITLE,
        "source": "Reuters",
        "tier": CredibilityTier.TIER_1,
        "published_at": now,
        "url": "https://www.reuters.com/markets/fed-inflation-bull-call-example",
        "summary": HEADLINE_TITLE,
    }
    assert upsert_headlines([headline], "rss") == 1
    assert upsert_chain(_chain_for(_call_debit_legs()), vendor="ibkr") > 0

    model_text = json.dumps({
        "executive_read": ["Inflation pressure points at a higher ES."],
        "regime_explanation": "inflation",
        "convergence": ["Gross", "Druckenmiller", "Dalio"],
        "dissent": [],
        "candidate_trades": [
            _candidate("bull_call_spread", _call_debit_legs(), name="ES 1x2 bull call vertical"),
        ],
    })
    captured: dict = {}

    class _Response:
        status_code = 200

        def json(self):
            return {
                "model": "grok-test",
                "choices": [{"message": {"content": model_text}}],
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["user"] = json["messages"][1]["content"]
            return _Response()

    monkeypatch.setattr(llm_client.httpx, "Client", _Client)

    poke(
        lookback="24h",
        market=None,
        risk_profile="balanced",
        fresh=True,
        live=False,
        dry_run=False,
        json_out=False,
    )

    assert captured.get("user"), "primary model was not called"
    assert HEADLINE_TITLE in captured["user"]
    assert list_paper_trades() == []
