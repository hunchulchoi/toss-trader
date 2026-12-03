from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

from .models import Candle, V2PositionPlan
from .setup_screening import (
    DEFAULT_POSITION_SIZING_POLICY,
    PositionSizeReference,
    PositionSizingPolicy,
    SetupContext,
    SetupDecision,
    SetupType,
    SlippageAssumption,
    evaluate_setup,
    position_size_reference,
)

SEOUL = ZoneInfo("Asia/Seoul")
GAP_UP_THRESHOLD = Decimal("0.04")
ADVERSE_SLIPPAGE = SlippageAssumption(
    entry_rate=Decimal("0.0005"),
    exit_rate=Decimal("0.0005"),
)
ATR_PERIOD = 14
BREAKEVEN_BUFFER = Decimal("1.003")
BREAKEVEN_TRIGGER_R = Decimal("1.5")
TRAILING_TRIGGER_R = Decimal("2.0")
TRAILING_ATR_MULTIPLE = Decimal("2.0")
TRAILING_MIN_PCT = Decimal("0.06")
DEFAULT_LEGACY_OVERSOLD_MAX_HOLD = 15
# Toss labels minute candles by their completion time. The 09:00-09:01 bar is
# therefore timestamped 09:01, not at the regular-session open.
COMPLETED_ONE_MINUTE_OFFSET = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class DailySetupCandidate:
    symbol: str
    signal_session: date
    close_price: Decimal
    setup_low: Decimal
    ma50: Decimal
    atr14: Decimal
    decision: SetupDecision


@dataclass(frozen=True, slots=True)
class ArmedTradePlan:
    symbol: str
    quantity: Decimal
    execution_reference: Decimal
    entry_price: Decimal
    stop_price: Decimal
    planned_heat: Decimal
    setups: tuple[SetupType, ...]
    setup_session: date
    ma50: Decimal
    signal_close: Decimal
    target_price: Decimal | None = None
    atr14: Decimal | None = None
    max_hold_sessions: int | None = None


@dataclass(frozen=True, slots=True)
class CandidateDecision:
    armed: bool
    reason: str
    plan: ArmedTradePlan | None
    detail: dict[str, Any] | None = None


def build_daily_candidate(
    candles: list[Candle], *, context: SetupContext
) -> DailySetupCandidate:
    decision = evaluate_setup(candles, context=context)
    setup_bar = candles[-1]
    return DailySetupCandidate(
        symbol=setup_bar.symbol,
        signal_session=context.signal_session,
        close_price=setup_bar.close_price,
        setup_low=setup_bar.low_price,
        ma50=decision.ma50,
        atr14=wilder_atr(candles, ATR_PERIOD),
        decision=decision,
    )


def arm_candidate(
    candidate: DailySetupCandidate,
    *,
    first_completed_bar: Candle,
    execution_bar: Candle,
    session_open_at: datetime,
    equity: Decimal,
    available_cash: Decimal,
    current_open_heat: Decimal = Decimal(0),
    current_cluster_heat: Decimal = Decimal(0),
    sizing_policy: PositionSizingPolicy = DEFAULT_POSITION_SIZING_POLICY,
) -> CandidateDecision:
    """Arm D+1 entry from a current completed regular-session 1m bar.

    The first bar supplies the actual opening gap and structural-stop validity.
    The execution bar supplies the current completed close used for sizing and
    paper execution. The caller owns completion/freshness checks.
    """
    _require_session_open_bar(
        first_completed_bar,
        session_open_at=session_open_at,
        signal_session=candidate.signal_session,
        symbol=candidate.symbol,
    )
    _require_execution_bar(
        execution_bar,
        first_completed_bar=first_completed_bar,
        session_open_at=session_open_at,
        symbol=candidate.symbol,
    )
    session_open_price = first_completed_bar.open_price
    execution_reference = execution_bar.close_price
    if not candidate.decision.approved:
        return CandidateDecision(
            armed=False,
            reason=_setup_v2_reason(candidate.decision),
            plan=None,
        )
    gap = session_open_price / candidate.close_price - Decimal(1)
    if gap >= GAP_UP_THRESHOLD:
        return CandidateDecision(
            armed=False,
            reason="setup-v2:violation:gap-up-chase",
            plan=None,
        )
    if not (
        Decimal(0)
        < candidate.setup_low
        < min(session_open_price, execution_reference)
    ):
        return CandidateDecision(
            armed=False,
            reason="setup-v2:violation:invalid-stop",
            plan=None,
        )
    sizing = position_size_reference(
        symbol=candidate.symbol,
        equity=equity,
        reference_price=execution_reference,
        stop_price=candidate.setup_low,
        atr=candidate.atr14,
        available_cash=available_cash,
        current_open_heat=current_open_heat,
        current_cluster_heat=current_cluster_heat,
        policy=sizing_policy,
        slippage=ADVERSE_SLIPPAGE,
    )
    if sizing.quantity <= 0:
        return CandidateDecision(
            armed=False,
            reason="setup-v2:violation:below-one-lot",
            plan=None,
            detail=_below_one_lot_detail(
                sizing,
                equity=equity,
                available_cash=available_cash,
                reference_price=execution_reference,
                stop_price=candidate.setup_low,
                atr14=candidate.atr14,
            ),
        )
    entry_price = execution_reference * (Decimal(1) + ADVERSE_SLIPPAGE.entry_rate)
    stop_price = execution_reference - sizing.effective_stop_distance
    target_price, max_hold_sessions = default_exit_targets(
        candidate.decision.setups,
        entry_price=entry_price,
        stop_price=stop_price,
    )
    return CandidateDecision(
        armed=True,
        reason="setup-v2:armed",
        plan=ArmedTradePlan(
            symbol=candidate.symbol,
            quantity=sizing.quantity,
            execution_reference=execution_reference,
            entry_price=entry_price,
            stop_price=stop_price,
            planned_heat=sizing.planned_heat,
            setups=candidate.decision.setups,
            setup_session=candidate.signal_session,
            ma50=candidate.ma50,
            signal_close=candidate.close_price,
            target_price=target_price,
            atr14=candidate.atr14,
            max_hold_sessions=max_hold_sessions,
        ),
    )


def default_exit_targets(
    setups: Sequence[SetupType | str],
    *,
    entry_price: Decimal,
    stop_price: Decimal,
) -> tuple[Decimal, int]:
    """Return default (target_price, max_hold_sessions) by setup archetype."""
    risk = entry_price - stop_price
    if risk <= 0:
        raise ValueError("entry_price must exceed stop_price")
    names = {str(item) for item in setups}
    if "breakout" in names or str(SetupType.PULLBACK) in names:
        r_multiple, max_hold = Decimal("3.5"), 20
    elif str(SetupType.OVERSOLD_REVERSAL) in names:
        r_multiple, max_hold = Decimal("2.5"), 12
    else:
        r_multiple, max_hold = Decimal("3.0"), 15
    return entry_price + risk * r_multiple, max_hold


def stop_touched(*, bar_low: Decimal, stop_price: Decimal) -> bool:
    if min(bar_low, stop_price) <= 0:
        raise ValueError("bar_low and stop_price must be positive")
    return bar_low <= stop_price


def target_touched(*, bar_high: Decimal, target_price: Decimal) -> bool:
    if min(bar_high, target_price) <= 0:
        raise ValueError("bar_high and target_price must be positive")
    return bar_high >= target_price


def ratchet_position_plan(
    plan: V2PositionPlan, *, bars: Sequence[Candle]
) -> V2PositionPlan:
    """Advance high-water mark and ratchet trailing stop upward (never down).

    - At +BREAKEVEN_TRIGGER_R (1.5R): locks breakeven stop (entry * 1.003 to
      cover KRX fees/tax), dropping `plan.current_open_heat` to 0.
    - At +TRAILING_TRIGGER_R (2.0R)+: trails below high-water mark by
      max(TRAILING_ATR_MULTIPLE * ATR14, TRAILING_MIN_PCT of HWM) = max(2.0 * ATR14, 6%).
    """
    if not bars:
        return plan
    observed_high = max(bar.high_price for bar in bars)
    prior_hwm = plan.high_water_mark or plan.entry_price
    new_hwm = max(prior_hwm, observed_high)
    risk = plan.entry_price - plan.stop_price
    new_trailing = plan.trailing_stop_price

    if new_hwm >= plan.entry_price + risk * BREAKEVEN_TRIGGER_R:
        breakeven = plan.entry_price * BREAKEVEN_BUFFER
        new_trailing = (
            max(new_trailing, breakeven) if new_trailing is not None else breakeven
        )

    if new_hwm >= plan.entry_price + risk * TRAILING_TRIGGER_R:
        atr_band = (
            plan.atr14 * TRAILING_ATR_MULTIPLE
            if plan.atr14 is not None
            else risk
        )
        pct_band = new_hwm * TRAILING_MIN_PCT
        trail_candidate = new_hwm - max(atr_band, pct_band)
        if trail_candidate > 0:
            new_trailing = (
                max(new_trailing, trail_candidate)
                if new_trailing is not None
                else trail_candidate
            )

    if new_hwm == plan.high_water_mark and new_trailing == plan.trailing_stop_price:
        return plan
    return replace(
        plan,
        high_water_mark=new_hwm,
        trailing_stop_price=new_trailing,
    )


def time_stop_triggered(
    plan: V2PositionPlan,
    *,
    elapsed_sessions: int,
    latest_close: Decimal,
) -> bool:
    """Exit stagnant positions held past max_hold_sessions without reaching +1R."""
    if elapsed_sessions <= 0 or latest_close <= 0:
        return False
    max_hold = plan.max_hold_sessions
    if max_hold is None:
        if str(SetupType.OVERSOLD_REVERSAL) in plan.setups:
            max_hold = DEFAULT_LEGACY_OVERSOLD_MAX_HOLD
        else:
            return False
    if elapsed_sessions < max_hold:
        return False
    risk = plan.entry_price - plan.stop_price
    # Only time-stop stagnant positions; let strong winners (>= +1R) ride trailing stop
    return latest_close < plan.entry_price + risk


def pullback_invalidated(
    plan: ArmedTradePlan,
    *,
    close_price: Decimal,
    current_ma50: Decimal | None = None,
) -> bool:
    if close_price <= 0:
        raise ValueError("close_price must be positive")
    if SetupType.PULLBACK not in plan.setups:
        return False
    reference_ma50 = (
        max(plan.ma50, current_ma50) if current_ma50 is not None else plan.ma50
    )
    return close_price < reference_ma50


def wilder_atr(candles: list[Candle], period: int = ATR_PERIOD) -> Decimal:
    if period <= 0:
        raise ValueError("ATR period must be positive")
    if len(candles) < period + 1:
        raise ValueError(f"Wilder ATR{period} needs {period + 1} candles")
    ranges = []
    for previous, current in pairwise(candles):
        ranges.append(
            max(
                current.high_price - current.low_price,
                abs(current.high_price - previous.close_price),
                abs(current.low_price - previous.close_price),
            )
        )
    if len(ranges) < period:
        raise ValueError(f"Wilder ATR{period} needs {period} true ranges")
    average = sum(ranges[:period], start=Decimal(0)) / Decimal(period)
    for true_range in ranges[period:]:
        average = (average * (period - 1) + true_range) / Decimal(period)
    return average


def _require_session_open_bar(
    bar: Candle,
    *,
    session_open_at: datetime,
    signal_session: date,
    symbol: str,
) -> None:
    if bar.interval != "1m":
        raise ValueError("first completed bar must be a 1m candle")
    if bar.symbol != symbol:
        raise ValueError("completed bar symbol must match the candidate")
    if session_open_at.tzinfo is None or session_open_at.utcoffset() is None:
        raise ValueError("session_open_at must include a timezone offset")
    if bar.timestamp != session_open_at + COMPLETED_ONE_MINUTE_OFFSET:
        raise ValueError(
            "completed bar timestamp must equal one minute after session_open_at"
        )
    if bar.timestamp.astimezone(SEOUL).date() <= signal_session:
        raise ValueError("session open must be after the setup signal session")


def _require_execution_bar(
    bar: Candle,
    *,
    first_completed_bar: Candle,
    session_open_at: datetime,
    symbol: str,
) -> None:
    if bar.interval != "1m":
        raise ValueError("execution bar must be a 1m candle")
    if bar.symbol != symbol:
        raise ValueError("execution bar symbol must match the candidate")
    if bar.timestamp < first_completed_bar.timestamp:
        raise ValueError("execution bar must not precede the first completed bar")
    if bar.timestamp.astimezone(SEOUL).date() != session_open_at.astimezone(
        SEOUL
    ).date():
        raise ValueError("execution bar must belong to the regular session date")


def _setup_v2_reason(decision: SetupDecision) -> str:
    parts = (
        *(f"missing:{item}" for item in decision.missing_checks),
        *(f"violation:{item}" for item in decision.violations),
    )
    if not parts:
        return "setup-v2:rejected"
    return "setup-v2:" + ",".join(parts)


def _below_one_lot_detail(
    sizing: PositionSizeReference,
    *,
    equity: Decimal,
    available_cash: Decimal,
    reference_price: Decimal,
    stop_price: Decimal,
    atr14: Decimal,
) -> dict[str, Any]:
    return {
        "limitingFactors": list(sizing.limiting_factors),
        "equity": str(equity),
        "availableCash": str(available_cash),
        "referencePrice": str(reference_price),
        "stopPrice": str(stop_price),
        "atr14": str(atr14),
        "quantity": str(sizing.quantity),
        "usableRiskBudget": str(sizing.usable_risk_budget),
        "requiredCash": str(sizing.required_cash),
        "effectiveStopDistance": str(sizing.effective_stop_distance),
        "atrStopFloor": str(sizing.atr_stop_floor),
        "structuralStopDistance": str(sizing.structural_stop_distance),
    }
