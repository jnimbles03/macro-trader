"""Empty validator key must not be reported as an adversarial accept.

Sample configuration leaves the validator key empty and mock mode off.
`select_trades` is the review step used by `macro-scout poke` and the web
`/poke` route. These tests are the spec for that step and for the validator
client it can delegate to: they fail while a missing key is stored as
`decision="accept"` and shown under the configured validator model.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.analysis.trade_selector import select_trades
from app.config import reload_settings
from app.models.headline import CredibilityTier, Headline, HeadlineCluster
from app.models.macro_signal import Regime, RegimeAssessment
from app.models.option_contract import OptionChain, OptionContract, OptionType
from app.reports.html_renderer import render_brief_html
from app.reports.markdown_renderer import render_brief
from app.reports.trade_report import TradeBrief

CONFIGURED_VALIDATOR = "claude-opus-4-7"
_FIXTURE_LINE = "Headlines align with fixture corpus."
_ACCEPT_LINE = re.compile(r"Opus validator:\*\*\s*ACCEPT", re.IGNORECASE)
_REVIEW_DECISIONS = {"accept", "revise", "reject"}


def _sample_defaults(monkeypatch: pytest.MonkeyPatch):
    """Match the sample env: primary configured, validator key empty, mock off."""
    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_MODEL", CONFIGURED_VALIDATOR)
    monkeypatch.setenv("XAI_API_KEY", "configured")
    monkeypatch.setenv("PAPER_MODE", "true")
    return reload_settings()


def _refuse_transport(monkeypatch: pytest.MonkeyPatch) -> dict:
    """A review call must not be able to succeed in this test."""
    attempts = {"anthropic": 0, "http": 0}

    def _anthropic(*_args, **_kwargs):
        attempts["anthropic"] += 1
        raise RuntimeError("validator transport refused")

    def _post(*_args, **_kwargs):
        attempts["http"] += 1
        raise RuntimeError("validator transport refused")

    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", _anthropic)
    monkeypatch.setattr(httpx.Client, "post", _post)
    return attempts


def _put(root, symbol, price, multiplier, strike, expiration, quote_time, bid, ask, delta):
    return OptionContract(
        root=root,
        underlying_symbol=symbol,
        underlying_price=price,
        option_type=OptionType.PUT,
        strike=strike,
        expiration=expiration,
        multiplier=multiplier,
        bid=bid,
        ask=ask,
        iv=0.07,
        delta=delta,
        gamma=0.1,
        theta=-0.004,
        vega=0.1,
        volume=1000,
        open_interest=5000,
        quote_time=quote_time,
    )


def _chain(root, symbol, price, multiplier, expiration, quote_time, contracts):
    return OptionChain(
        root=root,
        underlying_symbol=symbol,
        underlying_price=price,
        expiration=expiration,
        quote_time=quote_time,
        contracts=contracts,
        multiplier=multiplier,
    )


def _candidates_and_chains():
    expiration = (datetime.now(UTC) + timedelta(days=120)).date()
    quote_time = datetime.now(UTC)
    zn = _chain(
        "ZN", "ZNM7", 110.0, 1000.0, expiration, quote_time,
        [
            _put("ZN", "ZNM7", 110.0, 1000.0, 110.0, expiration, quote_time, 0.485, 0.495, -0.49),
            _put("ZN", "ZNM7", 110.0, 1000.0, 108.5, expiration, quote_time, 0.118, 0.122, -0.18),
        ],
    )
    es = _chain(
        "ES", "ESM7", 5180.0, 50.0, expiration, quote_time,
        [
            _put("ES", "ESM7", 5180.0, 50.0, 4900.0, expiration, quote_time, 6.50, 6.60, -0.10),
        ],
    )
    spread = {
        "slot": "spread",
        "name": "ZN bear put — unreviewed catalyst",
        "root": "ZN",
        "direction": "bearish",
        "structure": "bear_put_spread",
        "expiration": expiration.isoformat(),
        "legs": [
            {"action": "BUY", "option_type": "P", "strike": 110.0, "quantity": 1},
            {"action": "SELL", "option_type": "P", "strike": 108.5, "quantity": 1},
        ],
        "catalyst": "Headline is not in any supplied corpus",
        "causal_chain": "unsourced headline -> policy guess -> ZN put spread",
        "why_this_structure": "defined risk",
        "what_kills_thesis": "the headline was not checked",
        "why_probably_dumb": None,
    }
    yolo = {
        "slot": "yolo",
        "name": "ES long put — unreviewed catalyst",
        "root": "ES",
        "direction": "bearish",
        "structure": "single_long",
        "expiration": expiration.isoformat(),
        "legs": [
            {"action": "BUY", "option_type": "P", "strike": 4900.0, "quantity": 1},
        ],
        "catalyst": "Headline is not in any supplied corpus",
        "causal_chain": "unsourced headline -> equity drawdown -> long put",
        "why_this_structure": "premium-only risk",
        "what_kills_thesis": "the headline was not checked",
        "why_probably_dumb": "No second model has looked at this tail bet.",
    }
    return [spread, yolo], {"ZN": zn, "ES": es}, expiration


def _cluster():
    published = datetime.now(UTC)
    return HeadlineCluster(
        name="Unsourced refunding claim",
        channel="treasury_issuance",
        headlines=[
            Headline(
                title="Fabricated refunding story not in any corpus",
                source="Example Desk",
                tier=CredibilityTier.TIER_4,
                published_at=published,
                url="https://example.com/fabricated-refunding",
                category="treasury_issuance",
            )
        ],
        summary="A headline the validator was supposed to fact-check.",
        market_relevance=0.8,
        policy_relevance=0.7,
        surprise_factor=0.6,
        cross_asset_impact=0.5,
        time_sensitivity=0.5,
        vol_potential=0.4,
    )


def _disclosed(text: str) -> bool:
    lowered = text.lower()
    return "validator did not run" in lowered or "not reviewed" in lowered


def _brief(selector) -> TradeBrief:
    return TradeBrief(
        generated_at=datetime.now(UTC),
        headlines=[],
        clusters=[_cluster()],
        signals=[],
        regime=RegimeAssessment(
            regime=Regime.INFLATION_SCARE,
            confidence=0.72,
            explanation="Inflation scare used only so the selector does not short-circuit.",
        ),
        persona_top=[("Gross", 0.6, "rates, duration, carry")],
        selector=selector,
    )


def test_empty_validator_key_does_not_forge_accept(monkeypatch):
    settings = _sample_defaults(monkeypatch)
    attempts = _refuse_transport(monkeypatch)
    assert settings.mock_data is False
    assert settings.anthropic_api_key == ""
    assert settings.anthropic_model == CONFIGURED_VALIDATOR

    candidates, chains, _expiration = _candidates_and_chains()
    cluster = _cluster()
    try:
        selected = select_trades(
            regime=RegimeAssessment(
                regime=Regime.INFLATION_SCARE,
                confidence=0.72,
                explanation="Inflation scare used only so the selector does not short-circuit.",
            ),
            clusters=[cluster],
            chains_by_root=chains,
            candidate_trades=candidates,
            model_primary="grok-4.1",
            executive_read=["Unreviewed idea."],
            convergence=["Gross"],
            dissent=["Tepper"],
        )
    except Exception as exc:
        pytest.fail(
            "A missing validator key must end as not-reviewed or no-trade, "
            f"not raise {type(exc).__name__}"
        )

    problems: list[str] = []
    for name, slot in (("spread", selected.spread), ("yolo", selected.yolo)):
        trade = slot.trade
        if trade is None:
            continue
        verdict = trade.validator_verdict
        if verdict is not None and verdict.decision in _REVIEW_DECISIONS:
            problems.append(
                f"{name} stored validator decision {verdict.decision!r} "
                f"from model {trade.validator_model!r} "
                f"with news_check {verdict.news_check!r} "
                f"after anthropic_calls={attempts['anthropic']} http_calls={attempts['http']}"
            )
        dumped = trade.model_dump_json()
        if '"decision": "accept"' in dumped or '"decision":"accept"' in dumped:
            problems.append(f"{name} serializes an accept verdict for the paper log and --json poke")
        if _FIXTURE_LINE in dumped:
            problems.append(f"{name} serializes the canned fixture-corpus news check")

    brief = _brief(selected)
    markdown = render_brief(brief)
    html = render_brief_html(brief)
    for label, document in (("markdown", markdown), ("html", html)):
        if _FIXTURE_LINE in document:
            problems.append(f"{label} prints the canned fixture-corpus news check")
        if _ACCEPT_LINE.search(document):
            problems.append(
                f"{label} prints an ACCEPT verdict under {CONFIGURED_VALIDATOR}"
            )
        if not _disclosed(document):
            shown = "\n".join(
                line for line in document.splitlines()
                if "validator" in line.lower() or "fixture" in line.lower() or "ACCEPT" in line
            )
            problems.append(f"{label} does not say the validator did not run:\n{shown}")
    assert not problems, "\n".join(problems)


def test_validator_client_does_not_invent_accept_when_key_missing(monkeypatch):
    settings = _sample_defaults(monkeypatch)
    _refuse_transport(monkeypatch)
    from app.data.llm_client import OpusValidator, parse_json_or_empty

    client = OpusValidator(settings)
    try:
        response = client.critique(
            "review the trade",
            '{"trade": {"catalyst": "Headline is not in any supplied corpus"}}',
        )
    except Exception:
        return

    parsed = parse_json_or_empty(response.text)
    assert parsed.get("decision") != "accept"
    assert _FIXTURE_LINE not in response.text
    assert not (
        response.model == settings.anthropic_model and parsed.get("decision") == "accept"
    )
