"""Trade idea + leg + validator verdict models."""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.option_contract import OptionType


class TradeKind(str, Enum):
    DEFINED_RISK_SPREAD = "defined_risk_spread"
    YOLO_LONG = "yolo_long"


class SpreadStructure(str, Enum):
    BULL_CALL_SPREAD = "bull_call_spread"
    BEAR_PUT_SPREAD = "bear_put_spread"
    PUT_DEBIT_SPREAD = "put_debit_spread"
    CALL_DEBIT_SPREAD = "call_debit_spread"
    CALL_CREDIT_SPREAD = "call_credit_spread"
    PUT_CREDIT_SPREAD = "put_credit_spread"
    CALENDAR = "calendar"
    RATIO = "ratio"
    SINGLE_LONG = "single_long"


VERTICAL_STRUCTURES = frozenset({
    SpreadStructure.BULL_CALL_SPREAD,
    SpreadStructure.BEAR_PUT_SPREAD,
    SpreadStructure.PUT_DEBIT_SPREAD,
    SpreadStructure.CALL_DEBIT_SPREAD,
    SpreadStructure.CALL_CREDIT_SPREAD,
    SpreadStructure.PUT_CREDIT_SPREAD,
})


class TradeLeg(BaseModel):
    model_config = ConfigDict(frozen=True)
    action: Literal["BUY", "SELL"]
    quantity: int = Field(..., ge=1)
    option_type: OptionType
    strike: float
    expiration: date
    premium: float                  # debit positive, credit positive (sign carried in action)
    iv: float
    delta: float
    gamma: float
    theta: float
    vega: float


def naked_short_error(legs: list[TradeLeg]) -> str | None:
    """Return why the shorts in ``legs`` are not fully covered, or None if they are.

    A short is covered only by long quantity of the same option type that is
    still open when the short is: for every short expiration E, the long
    contracts expiring on or after E must number at least the short contracts
    expiring on or after E.
    """
    buys = [leg for leg in legs if leg.action == "BUY"]
    sells = [leg for leg in legs if leg.action == "SELL"]
    if sells and not buys:
        return "naked short rejected: short legs require offsetting long protection"
    for option_type in {s.option_type for s in sells}:
        same_type = [leg for leg in legs if leg.option_type == option_type]
        for exp in sorted({leg.expiration for leg in same_type if leg.action == "SELL"}):
            open_legs = [leg for leg in same_type if leg.expiration >= exp]
            short_qty = sum(leg.quantity for leg in open_legs if leg.action == "SELL")
            long_qty = sum(leg.quantity for leg in open_legs if leg.action == "BUY")
            if long_qty < short_qty:
                return (f"naked short rejected: short {option_type.value} quantity {short_qty} "
                        f"exceeds long protection quantity {long_qty} through {exp.isoformat()}")
    return None


def vertical_shape_error(structure: SpreadStructure, legs: list[TradeLeg]) -> str | None:
    """Return why ``legs`` are not a one-for-one vertical, or None if they are (or not a vertical)."""
    if structure not in VERTICAL_STRUCTURES:
        return None
    if len(legs) != 2 or {leg.action for leg in legs} != {"BUY", "SELL"}:
        return f"{structure.value} must be exactly one BUY leg and one SELL leg"
    if legs[0].option_type != legs[1].option_type or legs[0].expiration != legs[1].expiration:
        return f"{structure.value} legs must share option_type and expiration"
    if legs[0].quantity != legs[1].quantity:
        return (f"{structure.value} legs must have equal quantity "
                f"(got {legs[0].quantity} and {legs[1].quantity}); unequal size is a ratio")
    return None


class NoTradeReason(str, Enum):
    WEAK_SIGNAL = "weak_signal"
    CONFLICTING_PERSONAS = "conflicting_personas"
    MISSING_CHAIN_DATA = "missing_chain_data"
    STALE_QUOTES = "stale_quotes"
    WIDE_MARKETS = "wide_markets"
    NO_CLEAN_EXPRESSION = "no_clean_expression"
    INSUFFICIENT_LIQUIDITY = "insufficient_liquidity"
    RR_BELOW_FLOOR = "rr_below_floor"
    NAKED_SHORT_REJECTED = "naked_short_rejected"
    UNCAPPED_RISK = "uncapped_risk"
    VALIDATOR_REJECTED = "validator_rejected"
    UNSUPPORTED_ROOT = "unsupported_root"
    REGIME_NO_SIGNAL = "regime_no_signal"


class ValidatorVerdict(BaseModel):
    """Opus's adversarial review of a Grok-generated trade."""
    decision: Literal["accept", "revise", "reject"]
    news_check: str                          # plausibility of cited headlines
    trade_theory_check: str                  # coherence of causal chain
    risk_reward_check: str                   # 2:1 floor truly cleared, math sane
    option_strategy_check: str               # structure expresses thesis cleanly
    issues: list[str] = Field(default_factory=list)
    revisions_suggested: list[str] = Field(default_factory=list)
    confidence: float = Field(0.0, ge=0, le=1)


class TradeIdea(BaseModel):
    """The full trade card with risk math + validator output."""

    kind: TradeKind
    name: str
    root: str
    underlying_symbol: str
    direction: Literal["bullish", "bearish", "neutral", "long_vol", "short_vol"]
    structure: SpreadStructure
    expiration: date
    legs: list[TradeLeg]

    entry_debit_credit: float       # positive = debit; negative = credit
    max_loss: float                  # always positive dollars per spread
    max_profit: float                # always positive dollars per spread (or "inf" → use big number)
    breakeven: list[float]
    rr_ratio: float                  # max_profit / max_loss
    expected_move_pct: float | None = None
    probability_itm: float | None = None     # only when chain quality is high

    # liquidity / quality flags
    bid_ask_pct_worst: float
    min_volume: int
    min_open_interest: int

    # narrative
    catalyst: str
    causal_chain: str
    why_this_structure: str
    what_kills_thesis: str
    why_probably_dumb: str | None = None      # required for YOLO
    invalidation: str
    stop_logic: str
    profit_taking_logic: str

    # sizing
    suggested_contracts: int | None = None
    risk_dollars: float | None = None
    sizing_note: str | None = None

    # provenance
    cluster_names: list[str] = Field(default_factory=list)
    persona_attribution: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=datetime.utcnow)
    model_primary: str = ""
    validator_model: str = ""
    validator_verdict: ValidatorVerdict | None = None

    # === guards ===
    @model_validator(mode="after")
    def _validate(self):
        # Naked short rejected universally.
        if self.kind == TradeKind.YOLO_LONG:
            if self.structure != SpreadStructure.SINGLE_LONG:
                raise ValueError("YOLO trades must be single_long")
            if len(self.legs) != 1 or self.legs[0].action != "BUY":
                raise ValueError("YOLO must be exactly one long option (no naked shorts)")
            if self.why_probably_dumb is None or not self.why_probably_dumb.strip():
                raise ValueError("YOLO must include 'why this is probably dumb'")
        else:
            # Defined-risk: every short contract must be covered by long quantity of the
            # same type (no naked shorts permitted) and max_loss must be finite.
            err = naked_short_error(self.legs) or vertical_shape_error(self.structure, self.legs)
            if err:
                raise ValueError(err)
            if self.max_loss <= 0:
                raise ValueError("max_loss must be positive (defined-risk)")
            if not (self.max_loss < 1e9):
                raise ValueError("max_loss is not bounded — uncapped risk rejected")

            # Hard 2:1 floor.
            if self.rr_ratio < 2.0 - 1e-9:
                raise ValueError(f"defined-risk spread rr_ratio {self.rr_ratio:.2f} < 2.0 floor")

        return self


class NoTrade(BaseModel):
    """A NO TRADE response for a slot."""
    slot: Literal["spread", "yolo"]
    reason: NoTradeReason
    detail: str = ""


# Marker used in trade_selector return
NO_TRADE = "NO_TRADE"
