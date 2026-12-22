from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from enum import StrEnum
from itertools import pairwise
from zoneinfo import ZoneInfo

from .models import Candle, Side, TradeSignal
from .official_data import _PostgresConnectionAdapter
from .paper import toss_trade_costs
from .repository import MarketReadRepository


class SetupType(StrEnum):
    PULLBACK = "pullback"
    OVERSOLD_REVERSAL = "oversold-reversal"
    BREAKOUT = "breakout"
    FLOW_REVERSAL = "flow-reversal"
    HERMES_EXPERIMENTAL = "hermes-experimental-reference"


class ValuationTier(StrEnum):
    A = "A"
    B = "B"
    C = "C"

    @property
    def proposed_multiplier(self) -> Decimal:
        return {
            ValuationTier.A: Decimal("1.5"),
            ValuationTier.B: Decimal("1.0"),
            ValuationTier.C: Decimal("0.6"),
        }[self]


class EventGateStatus(StrEnum):
    ACTIVE_ENTRY_BLOCK = "active-entry-block"
    PREANNOUNCED_UNKNOWN = "preannounced-unknown"
    EXPIRED_UNRESOLVED = "expired-unresolved"


@dataclass(frozen=True, slots=True)
class EventGateEvidence:
    status: EventGateStatus
    event_family: str
    receipt_no: str
    report_name: str
    available_at: str
    blocked_through: str | None
    is_entry_blocking: bool
    is_preannounced: bool
    scheduled_for: str | None


@dataclass(frozen=True, slots=True)
class FlowObservation:
    symbol: str
    session_index: int
    session_date: date
    available_at: datetime
    foreign_net_buy: Decimal
    institutional_net_buy: Decimal
    trading_value: Decimal


@dataclass(frozen=True, slots=True)
class FlowSummary:
    latest_session: date
    previous_5d_ratio: Decimal
    current_5d_ratio: Decimal
    institutional_5d_ratio: Decimal
    foreign_reversal: bool
    institutional_confirmed: bool


@dataclass(frozen=True, slots=True)
class ValuationEvidence:
    forward_eps_growth: Decimal | None = None
    sector_per_percentile: Decimal | None = None
    sector_relative_overvalued: bool = False
    pure_technical_rebound: bool = False


@dataclass(frozen=True, slots=True)
class SetupContext:
    decision_at: datetime
    signal_session: date
    flow_observations: tuple[FlowObservation, ...] = ()
    valuation: ValuationEvidence | None = None
    stop_price: Decimal | None = None
    averaging_down: bool = False
    event_imminent: bool | None = None
    gap_up_chase: bool | None = None
    event_gate: EventGateEvidence | None = None


@dataclass(frozen=True, slots=True)
class SetupDecision:
    symbol: str
    approved: bool
    setups: tuple[SetupType, ...]
    violations: tuple[str, ...]
    missing_checks: tuple[str, ...]
    rsi14: Decimal
    ma50: Decimal
    ma200: Decimal
    ma50_distance: Decimal
    flow_stars: int
    flow_summary: FlowSummary | None
    valuation_tier: ValuationTier
    confidence_multiplier: Decimal
    proposed_confidence_multiplier: Decimal
    event_gate: EventGateEvidence | None = None


HERMES_EXPERIMENTAL_REFERENCE_VIOLATIONS = frozenset(
    {"falling-knife", "missing-price-setup", "rsi-chase"}
)


def hermes_experimental_can_arm(decision: SetupDecision) -> bool:
    if decision.approved:
        return True
    if decision.missing_checks:
        return False
    return set(decision.violations) <= HERMES_EXPERIMENTAL_REFERENCE_VIOLATIONS


def event_gate_shadow_detail(decision: SetupDecision) -> dict[str, object] | None:
    evidence = decision.event_gate
    if evidence is None:
        return None
    without_event = replace(
        decision,
        approved=False,
        violations=tuple(
            violation
            for violation in decision.violations
            if violation != "event-imminent"
        ),
        event_gate=None,
    )
    would_rule_approve = (
        not without_event.violations and not without_event.missing_checks
    )
    return {
        "eventGateShadow": {
            "status": evidence.status.value,
            "eventFamily": evidence.event_family,
            "receiptNo": evidence.receipt_no,
            "reportName": evidence.report_name,
            "availableAt": evidence.available_at,
            "blockedThrough": evidence.blocked_through,
            "scheduledFor": evidence.scheduled_for,
            "authoritativeBlocked": (
                "event-imminent" in decision.violations and not decision.approved
            ),
            "blockedThroughExpired": (
                evidence.status is EventGateStatus.EXPIRED_UNRESOLVED
            ),
            "wouldRuleApproveWithoutEvent": would_rule_approve,
            "wouldHermesReferenceArmWithoutEvent": (
                hermes_experimental_can_arm(without_event)
            ),
            "shadowOnly": True,
        }
    }


@dataclass(frozen=True, slots=True)
class PriceSetupEvidence:
    setups: tuple[SetupType, ...]
    rsi14: Decimal
    ma50: Decimal
    ma200: Decimal
    ma50_distance: Decimal


@dataclass(frozen=True, slots=True)
class EntryGateDecision:
    approved: bool
    reason: str | None = None


SetupContextFactory = Callable[[str, date, datetime, bool], SetupContext]


def _event_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("event time must include a timezone offset")
    return parsed


def _event_text(value: object) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, (date, datetime)) else str(value)


def _event_family(report_name: str) -> str:
    normalized = report_name.upper()
    if "기업설명회" in report_name or "(IR)" in normalized:
        return "investor-relations"
    if any(
        keyword in report_name
        for keyword in (
            "유상증자",
            "무상증자",
            "합병",
            "분할",
            "감자",
            "공개매수",
            "전환사채",
        )
    ):
        return "capital-action"
    if any(
        keyword in report_name
        for keyword in ("실적", "사업보고서", "반기보고서", "분기보고서")
    ):
        return "financial-report"
    return "other"


def _event_gate_evidence(
    row: object, *, status: EventGateStatus
) -> EventGateEvidence:
    if not isinstance(row, (list, tuple)) or len(row) != 7:
        raise TypeError("event gate row is invalid")
    report_name = str(row[1]).strip()
    return EventGateEvidence(
        status=status,
        event_family=_event_family(report_name),
        receipt_no=str(row[0]),
        report_name=report_name,
        available_at=str(_event_text(row[2])),
        blocked_through=_event_text(row[3]),
        is_entry_blocking=bool(row[4]),
        is_preannounced=bool(row[5]),
        scheduled_for=_event_text(row[6]),
    )


class StrictSetupV2EntryGate:
    def __init__(
        self,
        repository: MarketReadRepository,
        *,
        context_factory: SetupContextFactory | None = None,
        gap_up_threshold: Decimal = Decimal("0.03"),
    ) -> None:
        if gap_up_threshold < 0:
            raise ValueError("gap-up threshold must not be negative")
        self._repository = repository
        self._context_factory = context_factory or _missing_setup_context
        self._gap_up_threshold = gap_up_threshold

    def evaluate(self, signal: TradeSignal, now: datetime) -> EntryGateDecision:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("setup-v2 decision time must include a timezone offset")
        if signal.side is not Side.BUY:
            return EntryGateDecision(approved=True)
        candles = self._repository.latest_candles(signal.symbol, "1d", limit=200)
        if len(candles) < 200:
            return EntryGateDecision(
                approved=False,
                reason=f"setup-v2:missing:daily-candles({len(candles)}/200)",
            )
        latest = candles[-1]
        previous = candles[-2]
        gap_up = (
            latest.open_price / previous.close_price - Decimal(1)
            >= self._gap_up_threshold
        )
        signal_session = latest.timestamp.astimezone(ZoneInfo("Asia/Seoul")).date()
        context = self._context_factory(
            signal.symbol,
            signal_session,
            now,
            gap_up,
        )
        decision = evaluate_setup(candles, context=context)
        if decision.approved:
            return EntryGateDecision(approved=True)
        reasons = (
            *(f"missing:{value}" for value in decision.missing_checks),
            *(f"violation:{value}" for value in decision.violations),
        )
        return EntryGateDecision(
            approved=False,
            reason="setup-v2:" + ",".join(reasons),
        )


class OfficialSetupContextFactory:
    def __init__(
        self,
        database_path: str,
        *,
        postgres_parameters: Mapping[str, str | int] | None = None,
    ) -> None:
        self._database_path = database_path
        self._postgres_parameters = postgres_parameters

    def __call__(
        self,
        symbol: str,
        signal_session: date,
        decision_at: datetime,
        gap_up_chase: bool,
    ) -> SetupContext:
        decision_utc = decision_at.astimezone(ZoneInfo("UTC")).isoformat()
        decision_kst = decision_at.astimezone(ZoneInfo("Asia/Seoul")).isoformat()
        database_errors: list[type[Exception]] = [sqlite3.OperationalError]
        try:
            if self._postgres_parameters:
                try:
                    import psycopg
                except ImportError as error:
                    raise RuntimeError(
                        "PostgreSQL support requires: pip install 'toss-trader[postgres]'"
                    ) from error
                database_errors.append(psycopg.Error)
                connection = _PostgresConnectionAdapter(
                    psycopg.connect(
                        **self._postgres_parameters,
                        options="-c default_transaction_read_only=on",
                    )
                )
            else:
                connection = sqlite3.connect(self._database_path)
            flow_cutoff = (
                "available_at::timestamptz<=?::timestamptz"
                if self._postgres_parameters
                else "julianday(available_at)<=julianday(?)"
            )
            coverage = connection.execute(
                """SELECT 1 FROM market_pit_coverage
                WHERE dataset='events' AND status='SUCCESS'
                  AND coverage_start<=? AND coverage_end>=?
                  AND completed_at<=?
                ORDER BY completed_at DESC LIMIT 1""",
                (signal_session.isoformat(), signal_session.isoformat(), decision_utc),
            ).fetchone()
            event_imminent = None
            event_gate = None
            if coverage is not None:
                blocking_event = connection.execute(
                    """SELECT rcept_no, report_name, available_at,
                              blocked_through, is_entry_blocking,
                              is_preannounced, scheduled_for
                       FROM market_events_pit_v2
                    WHERE symbol=? AND available_at<=? AND is_entry_blocking=1
                      AND blocked_through IS NOT NULL AND ?<blocked_through
                    ORDER BY available_at DESC LIMIT 1""",
                    (symbol, decision_kst, decision_kst),
                ).fetchone()
                if blocking_event is not None:
                    event_imminent = True
                    event_gate = _event_gate_evidence(
                        blocking_event,
                        status=EventGateStatus.ACTIVE_ENTRY_BLOCK,
                    )
                else:
                    announced_event = connection.execute(
                        """SELECT announced.rcept_no, announced.report_name,
                                  announced.available_at,
                                  announced.blocked_through,
                                  announced.is_entry_blocking,
                                  announced.is_preannounced,
                                  announced.scheduled_for
                           FROM market_events_pit_v2 AS announced
                        WHERE announced.symbol=?
                          AND announced.available_at<=?
                          AND announced.is_preannounced=1
                          AND announced.scheduled_for IS NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM market_events_pit_v2 AS realized
                              WHERE realized.symbol=announced.symbol
                                AND realized.available_at>announced.available_at
                                AND realized.available_at<=?
                                AND realized.is_entry_blocking=1
                          )
                        ORDER BY announced.available_at DESC LIMIT 1""",
                        (symbol, decision_kst, decision_kst),
                    ).fetchone()
                    if announced_event is not None:
                        blocked_through = _event_datetime(announced_event[3])
                        available_dt = _event_datetime(announced_event[2])
                        report_name = str(announced_event[1]).strip()
                        family = _event_family(report_name)
                        is_expired = (
                            blocked_through is not None
                            and decision_at >= blocked_through
                        ) or (
                            blocked_through is None
                            and available_dt is not None
                            and decision_at >= available_dt + timedelta(days=5)
                        )
                        status = (
                            EventGateStatus.EXPIRED_UNRESOLVED
                            if is_expired
                            else EventGateStatus.PREANNOUNCED_UNKNOWN
                        )
                        event_gate = _event_gate_evidence(
                            announced_event,
                            status=status,
                        )
                        # Benign IR announcements and expired preannouncements
                        # no longer permanently deadlock entries.
                        event_imminent = (
                            not is_expired and family != "investor-relations"
                        )
                    else:
                        event_imminent = False
            rows = connection.execute(
                f"""WITH ranked_flow AS (
                    SELECT session_index, session_date, available_at,
                           foreign_net_buy, institutional_net_buy, trading_value,
                           ROW_NUMBER() OVER (
                               PARTITION BY session_date
                               ORDER BY CASE
                                   WHEN source LIKE 'krx:%' THEN 0
                                   WHEN source LIKE 'kis:%' THEN 1
                                   ELSE 2
                               END, available_at
                           ) AS source_rank
                    FROM market_flow_pit_v2
                    WHERE symbol=? AND session_date<=? AND {flow_cutoff}
                )
                SELECT session_index, session_date, available_at,
                       foreign_net_buy, institutional_net_buy, trading_value
                FROM ranked_flow
                WHERE source_rank=1
                ORDER BY session_index DESC LIMIT 6""",
                (symbol, signal_session.isoformat(), decision_utc),
            ).fetchall()
        except tuple(database_errors):
            return SetupContext(
                decision_at=decision_at,
                signal_session=signal_session,
                event_imminent=None,
                gap_up_chase=gap_up_chase,
            )
        finally:
            if "connection" in locals():
                connection.close()
        observations = tuple(
            FlowObservation(
                symbol=symbol,
                session_index=int(row[0]),
                session_date=date.fromisoformat(str(row[1])),
                available_at=datetime.fromisoformat(str(row[2])),
                foreign_net_buy=Decimal(str(row[3])),
                institutional_net_buy=Decimal(str(row[4])),
                trading_value=Decimal(str(row[5])),
            )
            for row in reversed(rows)
        )
        return SetupContext(
            decision_at=decision_at,
            signal_session=signal_session,
            flow_observations=observations,
            event_imminent=event_imminent,
            gap_up_chase=gap_up_chase,
            event_gate=event_gate,
        )


@dataclass(frozen=True, slots=True)
class PositionSizingPolicy:
    per_trade_risk_rate: Decimal = Decimal("0.015")
    max_open_heat_rate: Decimal = Decimal("0.06")
    max_cluster_heat_rate: Decimal = Decimal("0.03")
    max_order_notional: Decimal = Decimal(700000)
    atr_stop_multiple: Decimal = Decimal("1.8")
    lot_size: Decimal = Decimal(1)
    min_lot_risk_tolerance: Decimal = Decimal("1.5")
    # Skip an entry whose final planned heat is below this share of the
    # per-trade budget. 0 disables the floor (research/shadow policies).
    min_trade_risk_rate: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class SlippageAssumption:
    entry_rate: Decimal = Decimal(0)
    exit_rate: Decimal = Decimal(0)


LIVE_MIN_TRADE_RISK_RATE = Decimal("0.25")
DEFAULT_POSITION_SIZING_POLICY = PositionSizingPolicy(
    min_trade_risk_rate=LIVE_MIN_TRADE_RISK_RATE
)
NO_SLIPPAGE = SlippageAssumption()


@dataclass(frozen=True, slots=True)
class PositionSizeReference:
    approved: bool
    quantity: Decimal
    executable_notional: Decimal
    per_trade_budget: Decimal
    remaining_open_heat: Decimal
    remaining_cluster_heat: Decimal
    usable_risk_budget: Decimal
    structural_stop_distance: Decimal
    atr_stop_floor: Decimal
    effective_stop_distance: Decimal
    estimated_loss: Decimal
    planned_heat: Decimal
    required_cash: Decimal
    limiting_factors: tuple[str, ...]


def summarize_flow(
    observations: tuple[FlowObservation, ...],
    *,
    symbol: str,
    signal_session: date,
    decision_at: datetime,
) -> FlowSummary | None:
    if decision_at.tzinfo is None or decision_at.utcoffset() is None:
        raise ValueError("decision_at must include a timezone offset")
    if any(item.symbol != symbol for item in observations):
        raise ValueError("flow observations must match symbol")
    if any(
        item.available_at.tzinfo is None or item.available_at.utcoffset() is None
        for item in observations
    ):
        raise ValueError("flow available_at must include a timezone offset")
    if any(item.trading_value <= 0 for item in observations):
        raise ValueError("flow trading_value must be positive")
    if any(
        previous.session_date >= current.session_date
        or current.session_index <= previous.session_index
        for previous, current in pairwise(observations)
    ):
        raise ValueError("flow sessions must be strictly increasing")

    eligible = tuple(
        item
        for item in observations
        if item.session_date <= signal_session and item.available_at <= decision_at
    )
    if len(eligible) < 6:
        return None
    window = eligible[-6:]
    if any(
        current.session_index != previous.session_index + 1
        for previous, current in pairwise(window)
    ):
        return None
    previous = window[:5]
    current = window[1:]
    previous_ratio = _flow_ratio(previous, "foreign_net_buy")
    current_ratio = _flow_ratio(current, "foreign_net_buy")
    institutional_ratio = _flow_ratio(current, "institutional_net_buy")
    latest = window[-1]
    return FlowSummary(
        latest_session=latest.session_date,
        previous_5d_ratio=_rounded(previous_ratio),
        current_5d_ratio=_rounded(current_ratio),
        institutional_5d_ratio=_rounded(institutional_ratio),
        foreign_reversal=(
            previous_ratio < 0 < current_ratio and latest.foreign_net_buy > 0
        ),
        institutional_confirmed=(
            institutional_ratio > 0 and latest.institutional_net_buy > 0
        ),
    )


def evaluate_setup(
    candles: list[Candle], *, context: SetupContext
) -> SetupDecision:
    if context.decision_at.tzinfo is None or context.decision_at.utcoffset() is None:
        raise ValueError("decision_at must include a timezone offset")
    price = evaluate_price_setups(candles)
    latest = candles[-200:]
    closes = [item.close_price for item in latest]
    current = closes[-1]
    previous = latest[-2]
    candle = latest[-1]
    setups = list(price.setups)

    flow = summarize_flow(
        context.flow_observations,
        symbol=candle.symbol,
        signal_session=context.signal_session,
        decision_at=context.decision_at,
    )
    flow_stars = 0
    if flow is not None and flow.foreign_reversal:
        setups.append(SetupType.FLOW_REVERSAL)
        flow_stars = 2 if flow.institutional_confirmed else 1

    violations: list[str] = []
    if not any(
        setup
        in {
            SetupType.PULLBACK,
            SetupType.OVERSOLD_REVERSAL,
            SetupType.BREAKOUT,
        }
        for setup in setups
    ):
        violations.append("missing-price-setup")
    if price.rsi14 >= 78:
        violations.append("rsi-chase")
    if current / previous.close_price - Decimal(1) <= Decimal("-0.03"):
        violations.append("falling-knife")
    if (
        context.stop_price is not None
        and current <= context.stop_price * Decimal("1.05")
    ):
        violations.append("stop-line-proximity")
    if context.averaging_down:
        violations.append("averaging-down")
    if context.event_imminent is True:
        violations.append("event-imminent")
    if context.gap_up_chase is True:
        violations.append("gap-up-chase")

    missing_checks: list[str] = []
    if flow is None:
        missing_checks.append("flow-history")
    if context.event_imminent is None:
        missing_checks.append("event-calendar")
    if context.gap_up_chase is None:
        missing_checks.append("gap-up-review")

    tier = valuation_tier(context.valuation)
    return SetupDecision(
        symbol=candle.symbol,
        approved=not violations and not missing_checks,
        setups=tuple(setups),
        violations=tuple(violations),
        missing_checks=tuple(missing_checks),
        rsi14=price.rsi14,
        ma50=price.ma50,
        ma200=price.ma200,
        ma50_distance=price.ma50_distance,
        flow_stars=flow_stars,
        flow_summary=flow,
        valuation_tier=tier,
        confidence_multiplier=Decimal("1.0"),
        proposed_confidence_multiplier=tier.proposed_multiplier,
        event_gate=context.event_gate,
    )


def evaluate_price_setups(candles: list[Candle]) -> PriceSetupEvidence:
    _validate_candles(candles)
    latest = candles[-200:]
    closes = [item.close_price for item in latest]
    current = closes[-1]
    previous = latest[-2]
    candle = latest[-1]
    ma50 = _average(closes[-50:])
    ma200 = _average(closes)
    distance = current / ma50 - Decimal(1)
    rsi14 = _rsi(closes, 14)
    setups: list[SetupType] = []
    if current > ma50 > ma200 and Decimal(0) <= distance <= Decimal("0.05"):
        setups.append(SetupType.PULLBACK)
    if (
        rsi14 <= 35
        and candle.close_price > candle.open_price
        and current > previous.high_price
        and current > ma200
    ):
        setups.append(SetupType.OVERSOLD_REVERSAL)
    prior_20 = latest[-21:-1]
    prior_20_high = max(item.high_price for item in prior_20)
    avg_vol_20 = _average([item.volume for item in prior_20])
    if (
        current > prior_20_high
        and current > ma50 > ma200
        and candle.close_price > candle.open_price
        and avg_vol_20 > 0
        and candle.volume >= avg_vol_20 * Decimal("1.3")
    ):
        setups.append(SetupType.BREAKOUT)
    return PriceSetupEvidence(
        setups=tuple(setups),
        rsi14=_rounded(rsi14),
        ma50=_rounded(ma50),
        ma200=_rounded(ma200),
        ma50_distance=_rounded(distance),
    )


def valuation_tier(evidence: ValuationEvidence | None) -> ValuationTier:
    if evidence is None:
        return ValuationTier.B
    if evidence.sector_relative_overvalued or evidence.pure_technical_rebound:
        return ValuationTier.C
    if (
        evidence.forward_eps_growth is not None
        and evidence.forward_eps_growth >= Decimal("0.25")
        and evidence.sector_per_percentile is not None
        and evidence.sector_per_percentile <= Decimal("0.30")
    ):
        return ValuationTier.A
    return ValuationTier.B


def _missing_setup_context(
    symbol: str,
    signal_session: date,
    decision_at: datetime,
    gap_up_chase: bool,
) -> SetupContext:
    del symbol
    return SetupContext(
        decision_at=decision_at,
        signal_session=signal_session,
        event_imminent=None,
        gap_up_chase=gap_up_chase,
    )


def position_size_reference(
    *,
    symbol: str,
    equity: Decimal,
    reference_price: Decimal,
    stop_price: Decimal,
    atr: Decimal,
    available_cash: Decimal,
    current_open_heat: Decimal,
    current_cluster_heat: Decimal,
    policy: PositionSizingPolicy = DEFAULT_POSITION_SIZING_POLICY,
    slippage: SlippageAssumption = NO_SLIPPAGE,
) -> PositionSizeReference:
    _validate_sizing_inputs(
        equity=equity,
        reference_price=reference_price,
        stop_price=stop_price,
        atr=atr,
        available_cash=available_cash,
        current_open_heat=current_open_heat,
        current_cluster_heat=current_cluster_heat,
        policy=policy,
        slippage=slippage,
    )
    per_trade_budget = equity * policy.per_trade_risk_rate
    remaining_open = max(
        Decimal(0), equity * policy.max_open_heat_rate - current_open_heat
    )
    remaining_cluster = max(
        Decimal(0), equity * policy.max_cluster_heat_rate - current_cluster_heat
    )
    usable = min(per_trade_budget, remaining_open, remaining_cluster)
    structural_distance = reference_price - stop_price
    atr_floor = atr * policy.atr_stop_multiple
    effective_distance = max(structural_distance, atr_floor)
    exit_reference = reference_price - effective_distance
    if exit_reference <= 0:
        raise ValueError("effective stop distance must be below reference_price")

    entry_price = reference_price * (Decimal(1) + slippage.entry_rate)
    exit_price = exit_reference * (Decimal(1) - slippage.exit_rate)
    base_loss = entry_price - exit_price
    risk_quantity = _floor_lot(usable / base_loss, policy.lot_size)
    order_quantity = _floor_lot(
        policy.max_order_notional / entry_price, policy.lot_size
    )
    cash_quantity = _floor_lot(available_cash / entry_price, policy.lot_size)
    quantity = min(risk_quantity, order_quantity, cash_quantity)
    reduced_for_risk_costs = False
    reduced_for_cash_costs = False

    while quantity > 0:
        planned_heat, required_cash = _round_trip_risk(
            symbol=symbol,
            quantity=quantity,
            entry_price=entry_price,
            exit_price=exit_price,
        )
        if planned_heat <= usable and required_cash <= available_cash:
            break
        reduced_for_risk_costs |= planned_heat > usable
        reduced_for_cash_costs |= required_cash > available_cash
        quantity -= policy.lot_size
    if (
        quantity <= 0
        and policy.min_lot_risk_tolerance > Decimal("1.0")
        and min(order_quantity, cash_quantity) >= policy.lot_size
    ):
        # Allow a single lot on higher-priced leaders when its round-trip risk
        # stays within both tolerance * per_trade_budget and remaining portfolio heat.
        one_lot_heat, one_lot_cash = _round_trip_risk(
            symbol=symbol,
            quantity=policy.lot_size,
            entry_price=entry_price,
            exit_price=exit_price,
        )
        relaxed_cap = min(
            per_trade_budget * policy.min_lot_risk_tolerance,
            remaining_open,
            remaining_cluster,
        )
        if one_lot_heat <= relaxed_cap and one_lot_cash <= available_cash:
            quantity = policy.lot_size
    below_min_trade_risk = False
    if quantity > 0 and policy.min_trade_risk_rate > 0:
        # Leftover heat or cash can still fit a lot or two. Such a position
        # cannot move the portfolio but uses a daily BUY and a position slot.
        sized_heat, _ = _round_trip_risk(
            symbol=symbol,
            quantity=quantity,
            entry_price=entry_price,
            exit_price=exit_price,
        )
        if sized_heat < per_trade_budget * policy.min_trade_risk_rate:
            below_min_trade_risk = True
            quantity = Decimal(0)
    if quantity <= 0:
        quantity = Decimal(0)
        planned_heat = Decimal(0)
        required_cash = Decimal(0)
    else:
        planned_heat, required_cash = _round_trip_risk(
            symbol=symbol,
            quantity=quantity,
            entry_price=entry_price,
            exit_price=exit_price,
        )

    factors = _limiting_factors(
        quantity=quantity,
        risk_quantity=risk_quantity,
        order_quantity=order_quantity,
        cash_quantity=cash_quantity,
        per_trade_budget=per_trade_budget,
        remaining_open=remaining_open,
        remaining_cluster=remaining_cluster,
        usable=usable,
        reduced_for_risk_costs=reduced_for_risk_costs,
        reduced_for_cash_costs=reduced_for_cash_costs,
        below_min_trade_risk=below_min_trade_risk,
    )
    return PositionSizeReference(
        approved=quantity > 0,
        quantity=quantity,
        executable_notional=quantity * reference_price,
        per_trade_budget=per_trade_budget,
        remaining_open_heat=remaining_open,
        remaining_cluster_heat=remaining_cluster,
        usable_risk_budget=usable,
        structural_stop_distance=structural_distance,
        atr_stop_floor=atr_floor,
        effective_stop_distance=effective_distance,
        estimated_loss=planned_heat,
        planned_heat=planned_heat,
        required_cash=required_cash,
        limiting_factors=factors,
    )


def _round_trip_risk(
    *, symbol: str, quantity: Decimal, entry_price: Decimal, exit_price: Decimal
) -> tuple[Decimal, Decimal]:
    buy = TradeSignal(
        signal_id="setup-size-buy",
        symbol=symbol,
        side=Side.BUY,
        reference_price=entry_price,
        quantity=quantity,
        reason="setup sizing",
    )
    sell = TradeSignal(
        signal_id="setup-size-sell",
        symbol=symbol,
        side=Side.SELL,
        reference_price=exit_price,
        quantity=quantity,
        reason="setup sizing",
    )
    buy_costs = toss_trade_costs(buy)
    sell_costs = toss_trade_costs(sell)
    principal_loss = (entry_price - exit_price) * quantity
    return (
        principal_loss + buy_costs.total + sell_costs.total,
        buy.notional + buy_costs.total,
    )


def _limiting_factors(
    *,
    quantity: Decimal,
    risk_quantity: Decimal,
    order_quantity: Decimal,
    cash_quantity: Decimal,
    per_trade_budget: Decimal,
    remaining_open: Decimal,
    remaining_cluster: Decimal,
    usable: Decimal,
    reduced_for_risk_costs: bool,
    reduced_for_cash_costs: bool,
    below_min_trade_risk: bool = False,
) -> tuple[str, ...]:
    factors: list[str] = []
    if usable == per_trade_budget:
        factors.append("per-trade-risk")
    if usable == remaining_open:
        factors.append("open-heat")
    if usable == remaining_cluster:
        factors.append("cluster-heat")
    if quantity == order_quantity:
        factors.append("max-order-notional")
    if quantity == cash_quantity or reduced_for_cash_costs:
        factors.append("available-cash")
    if reduced_for_risk_costs:
        factors.append("round-trip-costs")
    if below_min_trade_risk:
        factors.append("min-trade-risk")
    if quantity == 0:
        factors.append("below-one-lot")
    return tuple(dict.fromkeys(factors))


def _validate_sizing_inputs(
    *,
    equity: Decimal,
    reference_price: Decimal,
    stop_price: Decimal,
    atr: Decimal,
    available_cash: Decimal,
    current_open_heat: Decimal,
    current_cluster_heat: Decimal,
    policy: PositionSizingPolicy,
    slippage: SlippageAssumption,
) -> None:
    if equity <= 0:
        raise ValueError("equity must be positive")
    if not Decimal(0) < stop_price < reference_price:
        raise ValueError("stop_price must satisfy 0 < stop < reference_price")
    if atr <= 0:
        raise ValueError("atr must be positive")
    if min(available_cash, current_open_heat, current_cluster_heat) < 0:
        raise ValueError("cash and heat values must not be negative")
    rates = (
        policy.per_trade_risk_rate,
        policy.max_open_heat_rate,
        policy.max_cluster_heat_rate,
    )
    if any(not Decimal(0) < rate <= 1 for rate in rates):
        raise ValueError("risk rates must satisfy 0 < rate <= 1")
    if min(
        reference_price,
        policy.max_order_notional,
        policy.atr_stop_multiple,
        policy.lot_size,
    ) <= 0:
        raise ValueError("price and sizing policy values must be positive")
    if any(not Decimal(0) <= rate < 1 for rate in (slippage.entry_rate, slippage.exit_rate)):
        raise ValueError("slippage rates must satisfy 0 <= rate < 1")


def _floor_lot(value: Decimal, lot_size: Decimal) -> Decimal:
    return (value / lot_size).to_integral_value(rounding=ROUND_FLOOR) * lot_size


def _flow_ratio(
    observations: tuple[FlowObservation, ...], field: str
) -> Decimal:
    numerator = sum(
        (getattr(item, field) for item in observations), start=Decimal(0)
    )
    denominator = sum(
        (item.trading_value for item in observations), start=Decimal(0)
    )
    return numerator / denominator


def _validate_candles(candles: list[Candle]) -> None:
    if len(candles) < 200:
        raise ValueError(f"need 200 daily candles, found {len(candles)}")
    latest = candles[-200:]
    if any(item.interval != "1d" for item in latest):
        raise ValueError("setup screening requires daily candles")
    if len({item.symbol for item in latest}) != 1:
        raise ValueError("setup screening candles must share one symbol")


def _rsi(closes: list[Decimal], period: int) -> Decimal:
    changes = [current - previous for previous, current in pairwise(closes)]
    gains = [max(change, Decimal(0)) for change in changes]
    losses = [max(-change, Decimal(0)) for change in changes]
    average_gain = _average(gains[:period])
    average_loss = _average(losses[:period])
    for gain, loss in zip(gains[period:], losses[period:]):
        average_gain = (average_gain * (period - 1) + gain) / period
        average_loss = (average_loss * (period - 1) + loss) / period
    if average_gain == 0 and average_loss == 0:
        return Decimal(50)
    if average_loss == 0:
        return Decimal(100)
    relative_strength = average_gain / average_loss
    return Decimal(100) - Decimal(100) / (Decimal(1) + relative_strength)


def _average(values: list[Decimal]) -> Decimal:
    return sum(values, start=Decimal(0)) / Decimal(len(values))


def _rounded(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.0001"))
