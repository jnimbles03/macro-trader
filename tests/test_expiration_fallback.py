"""Missing requested expiration must not be priced from another contract month.

The warehouse often holds one chain per root (the front month the scheduled
ingest job stores). The causal engine names an expiration before any chain is
loaded. If that date was never ingested, the slot has to be NO TRADE. Pricing
the newest chain of any expiration, then keeping the original catalyst text,
recommends a different month than the thesis.

These tests fail while that fallback is in place.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from app.analysis.trade_selector import select_trades
from app.data.cache import reset_cache
from app.data.option_chain import fetch_chains_for_candidates
from app.models.headline import CredibilityTier
from app.models.macro_signal import Regime, RegimeAssessment
from app.models.option_contract import OptionChain, OptionContract, OptionType
from app.models.trade_idea import NoTradeReason
from app.reports.markdown_renderer import render_brief
from app.storage.repository import upsert_chain, upsert_headlines

FRONT = date(2026, 12, 18)
THESIS = date(2027, 3, 19)
DECOY = date(2027, 6, 18)
THESIS_ISO = THESIS.isoformat()

# Quotes that clear the liquidity, spread, reward, and YOLO-premium gates.
# The front month decays faster (more negative theta) than the decoy month.
FRONT_LONG_THETA = -0.0800
FRONT_SHORT_THETA = -0.0400
DECOY_THETA = -0.0010
ES_FRONT_THETA = -1.5000


@pytest.fixture
def warehouse(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "false")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "scout.db"))
    monkeypatch.setenv("XAI_API_KEY", "test-placeholder-not-a-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("PAPER_MODE", "true")
    monkeypatch.setenv("DEFAULT_ACCOUNT_SIZE", "100000")
    monkeypatch.setenv("MIN_OPTION_VOLUME", "50")
    monkeypatch.setenv("MIN_OPEN_INTEREST", "100")
    monkeypatch.setenv("MAX_CHAIN_STALENESS_MIN", "1440")
    from app.config import reload_settings
    from app.storage.migrations import init_schema

    reload_settings()
    reset_cache()
    init_schema()
    yield
    reset_cache()
    reload_settings()


def _contract(root, symbol, underlying, strike, quote_time, *,
              bid, ask, iv, delta, gamma, theta, vega, expiration,
              multiplier, volume=800, open_interest=5000):
    return OptionContract(
        root=root, underlying_symbol=symbol, underlying_price=underlying,
        option_type=OptionType.PUT, strike=strike, expiration=expiration,
        multiplier=multiplier, bid=bid, ask=ask, iv=iv, delta=delta,
        gamma=gamma, theta=theta, vega=vega, volume=volume,
        open_interest=open_interest, quote_time=quote_time,
    )


def _zn_chain(expiration: date, quote_time: datetime, *, long_theta: float,
              short_theta: float, long_bid: float, long_ask: float,
              short_bid: float, short_ask: float) -> OptionChain:
    common = dict(root="ZN", symbol="ZNZ6", underlying=110.5, quote_time=quote_time,
                  expiration=expiration, multiplier=1000.0)
    return OptionChain(
        root="ZN", underlying_symbol="ZNZ6", underlying_price=110.5,
        expiration=expiration, quote_time=quote_time, multiplier=1000.0,
        contracts=[
            _contract(**common, strike=110.0, bid=long_bid, ask=long_ask, iv=0.11,
                      delta=-0.48, gamma=0.20, theta=long_theta, vega=0.10),
            _contract(**common, strike=108.5, bid=short_bid, ask=short_ask, iv=0.12,
                      delta=-0.20, gamma=0.10, theta=short_theta, vega=0.05,
                      volume=600, open_interest=4000),
        ],
    )


def _es_chain(expiration: date, quote_time: datetime, *, theta: float,
              bid: float, ask: float) -> OptionChain:
    return OptionChain(
        root="ES", underlying_symbol="ESZ6", underlying_price=5200.0,
        expiration=expiration, quote_time=quote_time, multiplier=50.0,
        contracts=[_contract(
            "ES", "ESZ6", 5200.0, 4900.0, quote_time, bid=bid, ask=ask,
            iv=0.20, delta=-0.12, gamma=0.001, theta=theta, vega=2.0,
            expiration=expiration, multiplier=50.0, volume=1000, open_interest=8000,
        )],
    )


def _store_front_and_decoy() -> tuple[datetime, datetime]:
    now = datetime.now(UTC)
    older = now - timedelta(hours=6)
    upsert_chain(_zn_chain(
        FRONT, now, long_theta=FRONT_LONG_THETA, short_theta=FRONT_SHORT_THETA,
        long_bid=0.40, long_ask=0.42, short_bid=0.100, short_ask=0.104,
    ))
    upsert_chain(_zn_chain(
        DECOY, older, long_theta=DECOY_THETA, short_theta=DECOY_THETA,
        long_bid=1.90, long_ask=1.98, short_bid=1.20, short_ask=1.26,
    ))
    upsert_chain(_es_chain(FRONT, now, theta=ES_FRONT_THETA, bid=5.90, ask=6.10))
    upsert_chain(_es_chain(DECOY, older, theta=DECOY_THETA, bid=18.0, ask=18.8))
    return now, older


def _spread(expiration: str, *, catalyst: str | None = None) -> dict:
    when = catalyst or (
        f"Thesis is the {THESIS_ISO} quarterly cycle, not the front month."
    )
    return {
        "slot": "spread",
        "name": "ZN bear put — March quarterly cycle",
        "root": "ZN",
        "direction": "bearish",
        "structure": "bear_put_spread",
        "expiration": expiration,
        "legs": [
            {"action": "BUY", "option_type": "P", "strike": 110.0, "premium": 9.99},
            {"action": "SELL", "option_type": "P", "strike": 108.5, "premium": 9.50},
        ],
        "catalyst": when,
        "causal_chain": f"Headline dates the move into {expiration}; bear put expresses that cycle.",
        "why_this_structure": "Defined risk for a drift into the named expiration.",
        "what_kills_thesis": "A dovish repricing before that expiration.",
        "why_probably_dumb": None,
    }


def _yolo(expiration: str) -> dict:
    return {
        "slot": "yolo",
        "name": "ES long put — March quarterly cycle",
        "root": "ES",
        "direction": "bearish",
        "structure": "single_long",
        "expiration": expiration,
        "legs": [
            {"action": "BUY", "option_type": "P", "strike": 4900.0, "premium": 99.0},
        ],
        "catalyst": f"Tail expression for the {expiration} cycle named in the headline.",
        "causal_chain": f"Headline -> de-grossing into {expiration} -> long put.",
        "why_this_structure": "Single long put keeps the tail.",
        "what_kills_thesis": "Stimulus headline inside the window.",
        "why_probably_dumb": "Premium burn if the move is not inside this expiration.",
    }


def _regime() -> RegimeAssessment:
    return RegimeAssessment(
        regime=Regime.POLICY_MISTAKE,
        confidence=0.7,
        explanation="Policy cluster dominant.",
    )


def _describe(trade) -> str:
    if trade is None:
        return "slot was NO TRADE"
    legs = ", ".join(
        f"{leg.strike:g} prem={leg.premium:.4f} theta={leg.theta:.4f} exp={leg.expiration}"
        for leg in trade.legs
    )
    return (
        f"accepted {trade.root} exp={trade.expiration} rr={trade.rr_ratio:.2f} "
        f"legs=[{legs}] catalyst={trade.catalyst!r}"
    )


def _assert_no_trade(slot, requested: str) -> None:
    assert slot.trade is None, (
        f"priced a different contract than {requested}: {_describe(slot.trade)}"
    )
    assert slot.no_trade_reason == NoTradeReason.MISSING_CHAIN_DATA


def _assert_chain_matches_request(chains: dict, root: str, requested: date) -> None:
    chain = chains.get(root)
    assert chain is None or chain.expiration == requested, (
        f"{root} requested {requested.isoformat()} but lookup returned "
        f"{None if chain is None else chain.expiration.isoformat()} "
        f"(theta {[c.theta for c in (chain.contracts if chain else [])]})"
    )


# ---------------------------------------------------------------------------
# Warehouse lookup
# ---------------------------------------------------------------------------
def test_missing_expiration_does_not_return_another_month(warehouse):
    _store_front_and_decoy()
    chains = fetch_chains_for_candidates([_spread(THESIS_ISO), _yolo(THESIS_ISO)], fresh=True)
    _assert_chain_matches_request(chains, "ZN", THESIS)
    _assert_chain_matches_request(chains, "ES", THESIS)
    # The front-month quotes must not be what a caller then hydrates.
    assert "ZN" not in chains
    assert "ES" not in chains


def test_omitted_expiration_does_not_load_the_newest_chain(warehouse):
    _store_front_and_decoy()
    candidate = _spread(THESIS_ISO)
    del candidate["expiration"]
    chains = fetch_chains_for_candidates([candidate], fresh=True)
    assert "ZN" not in chains, (
        f"no requested expiration still loaded {chains['ZN'].expiration.isoformat()}"
    )


def test_cached_chain_is_not_served_for_a_different_expiration(warehouse):
    """Cache key is per root. A chain loaded for one expiration must not
    satisfy a later request for another expiration inside the TTL."""
    _store_front_and_decoy()
    first = fetch_chains_for_candidates([_spread(FRONT.isoformat())], fresh=True)
    assert first["ZN"].expiration == FRONT

    second = fetch_chains_for_candidates([_spread(THESIS_ISO)], fresh=False)
    _assert_chain_matches_request(second, "ZN", THESIS)
    assert "ZN" not in second


def test_live_miss_does_not_fall_back_to_another_expiration(warehouse, monkeypatch):
    """`--live` tries the requested expiration, then uses the same warehouse
    fallback when that snapshot is absent."""
    _store_front_and_decoy()
    seen: dict = {}

    def ingest(*, root, expiration=None, strikes=None, num_strikes=41, **kwargs):
        seen["root"] = root
        seen["expiration"] = expiration
        return 0

    monkeypatch.setattr("app.ingest.ibkr_chain.ingest", ingest)
    chains = fetch_chains_for_candidates([_spread(THESIS_ISO)], fresh=True, live=True)
    assert seen["expiration"] == THESIS_ISO
    _assert_chain_matches_request(chains, "ZN", THESIS)
    assert "ZN" not in chains


def test_exact_expiration_is_used_when_it_is_stored(warehouse):
    _store_front_and_decoy()
    chains = fetch_chains_for_candidates([_spread(FRONT.isoformat())], fresh=True)
    chain = chains["ZN"]
    assert chain.expiration == FRONT
    by_strike = {c.strike: c for c in chain.contracts}
    assert by_strike[110.0].theta == FRONT_LONG_THETA
    assert by_strike[110.0].mid == pytest.approx(0.41)


# ---------------------------------------------------------------------------
# Hydration + risk checks
# ---------------------------------------------------------------------------
def test_selector_rejects_a_chain_from_a_different_expiration(warehouse):
    now = datetime.now(UTC)
    chain = _zn_chain(
        FRONT, now, long_theta=FRONT_LONG_THETA, short_theta=FRONT_SHORT_THETA,
        long_bid=0.40, long_ask=0.42, short_bid=0.100, short_ask=0.104,
    )
    out = select_trades(
        regime=_regime(),
        clusters=[],
        chains_by_root={"ZN": chain},
        candidate_trades=[_spread(THESIS_ISO)],
        model_primary="grok-test",
        executive_read=[],
        convergence=[],
        dissent=[],
    )
    _assert_no_trade(out.spread, THESIS_ISO)
    assert not any(r.get("reason") == "validator_rejected" for r in out.rejected)


def test_sibling_candidate_does_not_inherit_another_expirations_chain(warehouse):
    """One chain is loaded per root, from the earliest requested expiration.
    A later-dated candidate for that root must not be priced from it."""
    _store_front_and_decoy()
    march = _spread(THESIS_ISO)
    december = _yolo(FRONT.isoformat())
    december["root"] = "ZN"
    december["name"] = "ZN long put — front month"
    chains = fetch_chains_for_candidates([march, december], fresh=True)
    out = select_trades(
        regime=_regime(),
        clusters=[],
        chains_by_root=chains,
        candidate_trades=[march, december],
        model_primary="grok-test",
        executive_read=[],
        convergence=[],
        dissent=[],
    )
    _assert_no_trade(out.spread, THESIS_ISO)
    if out.yolo.trade is not None:
        assert out.yolo.trade.expiration == FRONT
        assert all(leg.expiration == FRONT for leg in out.yolo.trade.legs)
        assert all(leg.theta == FRONT_LONG_THETA for leg in out.yolo.trade.legs)


# ---------------------------------------------------------------------------
# Full poke path: headline -> model JSON -> lookup -> risk -> brief
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, payload: dict):
        self.status_code = 200
        self.text = json.dumps(payload)
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    """Stand-in for the xAI HTTP response the Grok client parses.

    The expiration is copied from an ISO date in the headline titles the
    causal engine put in the user message. Wire shape matches
    `GrokClient._chat_with_retry`: choices[0].message.content.
    """

    captured: dict = {}

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, headers=None, **kwargs):
        body = kwargs["json"]
        user = body["messages"][1]["content"]
        system = body["messages"][0]["content"]
        _FakeClient.captured = {"url": url, "system": system, "user": user}
        payload = json_loads_input(user)
        titles = [
            h["title"]
            for cluster in payload["clusters"]
            for h in cluster["headlines"]
        ]
        expiration = next(
            (token for title in titles for token in title.split() if _is_iso(token)),
            None,
        )
        assert expiration, titles
        content = {
            "executive_read": ["Policy headline names a later contract month."],
            "regime_explanation": payload.get("regime_explanation", ""),
            "convergence": ["Gross"],
            "dissent": [],
            "candidate_trades": [_spread(expiration), _yolo(expiration)],
        }
        return _FakeResponse({
            "model": "grok-test",
            "choices": [{"message": {"content": json.dumps(content)}}],
        })


def json_loads_input(user: str) -> dict:
    assert user.startswith("INPUT:\n"), user[:40]
    return json.loads(user.removeprefix("INPUT:\n"))


def _is_iso(token: str) -> bool:
    if len(token) != 10 or token[4] != "-" or token[7] != "-":
        return False
    try:
        date.fromisoformat(token)
    except ValueError:
        return False
    return True


def test_brief_does_not_price_fallback_quotes_for_headline_expiration(warehouse, monkeypatch):
    _store_front_and_decoy()
    upsert_headlines([{
        "url": "https://www.reuters.com/markets/fed-2027-03-19-cycle",
        "title": f"Fed path reprices into the {THESIS_ISO} quarterly options cycle",
        "source": "Reuters",
        "tier": CredibilityTier.TIER_1,
        "published_at": datetime.now(UTC),
        "category": "monetary_policy",
        "summary": f"Desk notes point at the {THESIS_ISO} contract, not the front month.",
    }], vendor="rss")

    monkeypatch.setattr("app.data.llm_client.httpx.Client", _FakeClient)
    from app.reports.trade_report import generate_trade_brief

    brief = generate_trade_brief(lookback_hours=24, fresh=True, live=False)
    system = _FakeClient.captured["system"]
    user_payload = json_loads_input(_FakeClient.captured["user"])
    assert "chain hasn't been fetched yet" in system
    assert user_payload["chains"] == []
    assert any(THESIS_ISO in h["title"] for c in user_payload["clusters"] for h in c["headlines"])

    _assert_no_trade(brief.selector.spread, THESIS_ISO)
    _assert_no_trade(brief.selector.yolo, THESIS_ISO)

    rendered = render_brief(brief)
    assert "Trade 1 — Defined-Risk Spread" in rendered
    assert "**NO TRADE**" in rendered
    # Front-month greeks/premiums must not show up as the recommended legs.
    assert "-0.0800" not in rendered
    assert "-1.5000" not in rendered
    assert "0.4100" not in rendered
    assert "6.0000" not in rendered
