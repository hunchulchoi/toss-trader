from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from .models import PaperFill, Side, TradeSignal, V2PositionPlan
from .paper import PaperLedgerStore
from .risk import (
    ADVISOR_VETO_PREFIX,
    STICKY_VETO_MARKER,
    RiskContext,
    RiskDecision,
    RiskLimits,
    RiskManager,
)


@dataclass(frozen=True, slots=True)
class PaperExecutionResult:
    decision: RiskDecision
    fill: PaperFill | None
    decision_id: str


@dataclass(frozen=True, slots=True)
class TradeAdvice:
    approved: bool
    rationale: str
    veto_codes: tuple[str, ...] = ()
    evidence: Mapping[str, object] | None = None
    conviction: str = "medium"
    size_multiplier: Decimal = Decimal("1.0")
    target_r_multiple: Decimal | None = None


HERMES_HUNTER_SIGNAL_REASON = "hermes Hunter momentum reclaim"
PRIOR_VETO_LOOKBACK = 200


class TradeAdvisor(Protocol):
    def advise(
        self,
        signal: TradeSignal,
        context: RiskContext,
        review: Mapping[str, object] | None = None,
    ) -> TradeAdvice: ...


class PaperTradingService:
    def __init__(
        self,
        *,
        ledger: PaperLedgerStore,
        risk_manager: RiskManager,
        initial_cash: Decimal = Decimal(1000000),
        advisor: TradeAdvisor | None = None,
    ) -> None:
        if initial_cash <= 0:
            raise ValueError("paper initial cash must be positive")
        self._ledger = ledger
        self._risk_manager = risk_manager
        self._preflight_risk_manager = RiskManager(RiskLimits())
        self._initial_cash = initial_cash
        self._advisor = advisor

    def has_position(self, symbol: str) -> bool:
        return self._ledger.position_quantity(symbol) > 0

    def position_quantity(self, symbol: str) -> Decimal:
        return self._ledger.position_quantity(symbol)

    def available_cash(self) -> Decimal:
        return self._ledger.cash_balance(self._initial_cash)

    def v2_position_plan(self, symbol: str) -> V2PositionPlan | None:
        return self._ledger.v2_position_plan(symbol)

    def v2_position_plans(self) -> dict[str, V2PositionPlan]:
        return self._ledger.v2_position_plans()

    def unplanned_position_symbols(self) -> tuple[str, ...]:
        held = {
            symbol
            for symbol, quantity in self._ledger.position_quantities().items()
            if quantity > 0
        }
        return tuple(sorted(held - self.v2_position_plans().keys()))

    def open_v2_heat(self) -> Decimal:
        return sum(
            (plan.current_open_heat for plan in self.v2_position_plans().values()),
            start=Decimal(0),
        )

    def cluster_v2_heat(self, cluster_id: str) -> Decimal:
        if not cluster_id.strip():
            raise ValueError("cluster_id must not be empty")
        return sum(
            (
                plan.current_open_heat
                for plan in self.v2_position_plans().values()
                if plan.cluster_id == cluster_id
            ),
            start=Decimal(0),
        )

    def store_v2_position_plan(self, plan: V2PositionPlan) -> None:
        self._ledger.upsert_v2_position_plan(plan)

    def update_v2_position_plan_tracking(
        self,
        symbol: str,
        *,
        high_water_mark: Decimal,
        trailing_stop_price: Decimal | None,
        evaluated_through: datetime | None = None,
    ) -> None:
        self._ledger.update_v2_position_plan_tracking(
            symbol,
            high_water_mark=high_water_mark,
            trailing_stop_price=trailing_stop_price,
            evaluated_through=evaluated_through,
        )

    def mark_v2_exit_pending(
        self, symbol: str, *, reason: str, triggered_at: datetime
    ) -> None:
        self._ledger.mark_v2_exit_pending(
            symbol, reason=reason, triggered_at=triggered_at
        )

    def clear_v2_position_plan(self, symbol: str) -> None:
        self._ledger.delete_v2_position_plan(symbol)

    def _prior_advisor_veto(self, signal: TradeSignal) -> str | None:
        if signal.side is not Side.BUY:
            return None
        rows = self._ledger.recent_risk_decisions(
            limit=PRIOR_VETO_LOOKBACK, symbol=signal.symbol, approved=False
        )
        return _prior_veto_rationale(rows, signal)

    def submit(
        self,
        signal: TradeSignal,
        *,
        now: datetime,
        market_close_at: datetime | None = None,
        market_is_business_day: bool = True,
        daily_return_rate: Decimal = Decimal(0),
        consecutive_api_errors: int = 0,
        new_buys_allowed: bool = True,
        market_review: Mapping[str, object] | None = None,
    ) -> PaperExecutionResult:
        costs = self._ledger.estimate_costs(signal)
        cash = self._ledger.cash_balance(self._initial_cash)
        context = RiskContext(
            now=now,
            market_close_at=market_close_at,
            market_is_business_day=market_is_business_day,
            position_notional=self._ledger.position_notional(
                signal.symbol, mark_price=signal.reference_price
            ),
            position_quantity=self._ledger.position_quantity(signal.symbol),
            available_cash=(
                cash - costs.total if signal.side is Side.BUY else cash
            ),
            daily_buy_count=self._ledger.daily_buy_count(now.date()),
            open_position_count=len(self._ledger.position_quantities()),
            daily_return_rate=daily_return_rate,
            consecutive_api_errors=consecutive_api_errors,
            seen_signal_ids=self._ledger.seen_signal_ids(),
            new_buys_allowed=new_buys_allowed,
        )
        decision: RiskDecision | None = None
        if self._advisor is not None:
            preflight = self._preflight_risk_manager.evaluate(signal, context)
            if not preflight.approved:
                decision = preflight
        if self._advisor is not None and decision is None:
            # Deterministic protective SELL exits and Hunter entries are advisory-only
            # so LLM latency/outages never block stop-loss or take-profit execution.
            advisory_only = signal.side is Side.SELL or (
                signal.side is Side.BUY
                and signal.reason == HERMES_HUNTER_SIGNAL_REASON
            )
            prior_veto = (
                None if advisory_only else self._prior_advisor_veto(signal)
            )
            try:
                if prior_veto is not None:
                    # A veto is final for that signal id. Re-asking every cycle
                    # until the model says yes would turn the veto into a delay.
                    advice = TradeAdvice(
                        approved=False,
                        rationale=f"{STICKY_VETO_MARKER}{prior_veto}",
                    )
                else:
                    advice = self._advisor.advise(
                        signal, context, review=market_review
                    )
                if (
                    advice.approved
                    and signal.side is Side.BUY
                    and advice.size_multiplier != Decimal("1.0")
                ):
                    scaled_qty = _scaled_buy_quantity(
                        signal=signal,
                        multiplier=advice.size_multiplier,
                        available_cash=cash,
                        max_order_notional=RiskLimits().max_order_notional,
                    )
                    if scaled_qty != signal.quantity:
                        signal = replace(signal, quantity=scaled_qty)
                        costs = self._ledger.estimate_costs(signal)
                        context = replace(context, available_cash=cash - costs.total)
                context = replace(
                    context,
                    advisor_status=(
                        f"advisory-{'approved' if advice.approved else 'rejected'}"
                        if advisory_only
                        else "approved" if advice.approved else "rejected"
                    ),
                    advisor_rationale=advice.rationale,
                )
            except Exception:  # noqa: BLE001
                context = replace(
                    context,
                    advisor_status=(
                        "advisory-unavailable" if advisory_only else "unavailable"
                    ),
                )
        if decision is None:
            decision = self._risk_manager.evaluate(signal, context)
        decision_id = self._ledger.record_risk_decision(
            signal,
            decision,
            context,
            evaluated_at=now,
        )
        fill = (
            self._ledger.execute(signal, executed_at=now) if decision.approved else None
        )
        return PaperExecutionResult(
            decision=decision,
            fill=fill,
            decision_id=decision_id,
        )


def _prior_veto_rationale(
    rows: list[dict[str, object]], signal: TradeSignal
) -> str | None:
    for row in rows:
        if row.get("signalId") != signal.signal_id or row.get("side") != "BUY":
            continue
        violations = row.get("violations")
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if isinstance(violation, str) and violation.startswith(
                ADVISOR_VETO_PREFIX
            ):
                rationale = violation[len(ADVISOR_VETO_PREFIX) :]
                return rationale.removeprefix(STICKY_VETO_MARKER)
    return None


def _scaled_buy_quantity(
    *,
    signal: TradeSignal,
    multiplier: Decimal,
    available_cash: Decimal,
    max_order_notional: Decimal,
) -> Decimal:
    clamped = min(max(multiplier, Decimal("0.5")), Decimal("1.5"))
    candidate = (signal.quantity * clamped).to_integral_value(rounding="ROUND_FLOOR")
    candidate = max(candidate, Decimal(1))
    max_by_notional = (
        max_order_notional / signal.reference_price
    ).to_integral_value(rounding="ROUND_FLOOR")
    max_by_cash = (
        available_cash / (signal.reference_price * Decimal("1.001"))
    ).to_integral_value(rounding="ROUND_FLOOR")
    bounded = min(candidate, max_by_notional, max_by_cash)
    return bounded if bounded >= Decimal(1) else signal.quantity
