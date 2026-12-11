import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

from toss_trader.execution import PaperTradingService, TradeAdvice
from toss_trader.models import Side, TradeSignal, V2PositionPlan
from toss_trader.paper import PaperLedger
from toss_trader.risk import RiskLimits, RiskManager


class PaperTradingServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ledger = PaperLedger(":memory:")
        self.service = PaperTradingService(
            ledger=self.ledger,
            risk_manager=RiskManager(RiskLimits()),
        )
        self.now = datetime(2026, 8, 12, 9, 0, tzinfo=UTC)

    def tearDown(self) -> None:
        self.ledger.close()

    def test_approved_signal_is_recorded(self) -> None:
        result = self.service.submit(
            TradeSignal(
                signal_id="approved-1",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(71000),
                quantity=Decimal(1),
                reason="test",
            ),
            now=self.now,
        )

        self.assertTrue(result.decision.approved)
        self.assertIsNotNone(result.fill)
        self.assertTrue(result.decision_id)
        decisions = self.ledger.recent_risk_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertTrue(decisions[0]["approved"])
        self.assertEqual(decisions[0]["availableCash"], "999990")

    def test_reports_open_and_cluster_v2_heat(self) -> None:
        for symbol, cluster, heat in (
            ("005930", "semiconductor", "3000"),
            ("000660", "semiconductor", "2000"),
            ("005380", "automotive", "1000"),
        ):
            self.service.store_v2_position_plan(
                V2PositionPlan(
                    symbol=symbol,
                    cluster_id=cluster,
                    setup_session=date(2026, 8, 17),
                    setups=("pullback",),
                    quantity=Decimal(1),
                    entry_price=Decimal(10000),
                    stop_price=Decimal(9000),
                    planned_heat=Decimal(heat),
                    ma50=Decimal(9500),
                    signal_close=Decimal(10000),
                    opened_at=self.now,
                )
            )

        self.assertEqual(self.service.open_v2_heat(), Decimal(6000))
        self.assertEqual(
            self.service.cluster_v2_heat("semiconductor"), Decimal(5000)
        )

    def test_reports_held_symbols_without_v2_plans(self) -> None:
        self.ledger.execute(
            TradeSignal(
                signal_id="legacy-buy",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(10000),
                quantity=Decimal(1),
                reason="legacy MA position",
            ),
            executed_at=self.now,
        )

        self.assertEqual(self.service.unplanned_position_symbols(), ("005930",))

    def test_rejected_signal_is_not_recorded(self) -> None:
        result = self.service.submit(
            TradeSignal(
                signal_id="too-large",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(71000),
                quantity=Decimal(10),
                reason="test",
            ),
            now=self.now,
        )

        self.assertFalse(result.decision.approved)
        self.assertIsNone(result.fill)
        self.assertFalse(self.ledger.recent_risk_decisions()[0]["approved"])
        self.assertEqual(self.ledger.daily_buy_count(self.now.date()), 0)

    def test_audit_failure_prevents_fill(self) -> None:
        signal = TradeSignal(
            signal_id="audit-write-failure",
            symbol="005930",
            side=Side.BUY,
            reference_price=Decimal(70000),
            quantity=Decimal(1),
            reason="audit must precede fill",
        )

        with (
            patch.object(
                self.ledger,
                "record_risk_decision",
                side_effect=RuntimeError("audit unavailable"),
            ),
            self.assertRaisesRegex(RuntimeError, "audit unavailable"),
        ):
            self.service.submit(signal, now=self.now)

        self.assertEqual(self.ledger.seen_signal_ids(), set())

    def test_rejects_buy_after_initial_cash_is_spent(self) -> None:
        service = PaperTradingService(
            ledger=self.ledger,
            risk_manager=RiskManager(RiskLimits()),
            initial_cash=Decimal(100000),
        )
        first = service.submit(
            TradeSignal(
                signal_id="cash-buy-1",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(71000),
                quantity=Decimal(1),
                reason="test",
            ),
            now=self.now,
        )
        second = service.submit(
            TradeSignal(
                signal_id="cash-buy-2",
                symbol="000660",
                side=Side.BUY,
                reference_price=Decimal(50000),
                quantity=Decimal(1),
                reason="test",
            ),
            now=self.now,
        )

        self.assertTrue(first.decision.approved)
        self.assertFalse(second.decision.approved)
        self.assertIn("insufficient-paper-cash", second.decision.violations)
        self.assertEqual(self.ledger.cash_balance(Decimal(100000)), Decimal(28990))
        decisions = self.ledger.recent_risk_decisions()
        self.assertEqual(len(decisions), 2)
        self.assertFalse(decisions[0]["approved"])
        self.assertEqual(
            decisions[0]["violations"], ["insufficient-paper-cash"]
        )

    def test_buy_fee_is_included_in_cash_preflight(self) -> None:
        service = PaperTradingService(
            ledger=self.ledger,
            risk_manager=RiskManager(RiskLimits()),
            initial_cash=Decimal(71000),
        )

        result = service.submit(
            TradeSignal(
                signal_id="fee-exceeds-cash",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(71000),
                quantity=Decimal(1),
                reason="fee-aware risk",
            ),
            now=self.now,
        )

        self.assertFalse(result.decision.approved)
        self.assertIn("insufficient-paper-cash", result.decision.violations)

    def test_hard_preflight_rejection_skips_advisor_and_remote_risk(self) -> None:
        advisor_calls: list[str] = []
        risk_calls: list[str] = []

        class Advisor:
            def advise(self, signal, context, review=None):  # type: ignore[no-untyped-def]
                advisor_calls.append(signal.signal_id)
                return TradeAdvice(approved=True, rationale="approve")

        class RemoteRisk:
            def evaluate(self, signal, context):  # type: ignore[no-untyped-def]
                risk_calls.append(signal.signal_id)
                return RiskManager(RiskLimits()).evaluate(signal, context)

        service = PaperTradingService(
            ledger=self.ledger,
            risk_manager=RemoteRisk(),  # type: ignore[arg-type]
            advisor=Advisor(),
        )

        result = service.submit(
            TradeSignal(
                signal_id="preflight-too-large",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(710000),
                quantity=Decimal(1),
                reason="test",
            ),
            now=self.now,
        )

        self.assertFalse(result.decision.approved)
        self.assertEqual(result.decision.violations, ("max-order-notional",))
        self.assertEqual(advisor_calls, [])
        self.assertEqual(risk_calls, [])
        self.assertEqual(len(self.ledger.recent_risk_decisions()), 1)

    def test_preflight_pass_calls_advisor_then_remote_risk_once(self) -> None:
        calls: list[str] = []

        class Advisor:
            def advise(self, signal, context, review=None):  # type: ignore[no-untyped-def]
                calls.append("advisor")
                return TradeAdvice(approved=False, rationale="strategy rejected")

        class RemoteRisk:
            def evaluate(self, signal, context):  # type: ignore[no-untyped-def]
                calls.append("risk")
                return RiskManager(RiskLimits()).evaluate(signal, context)

        service = PaperTradingService(
            ledger=self.ledger,
            risk_manager=RemoteRisk(),  # type: ignore[arg-type]
            advisor=Advisor(),
        )

        result = service.submit(
            TradeSignal(
                signal_id="preflight-pass",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(70000),
                quantity=Decimal(1),
                reason="test",
            ),
            now=self.now,
        )

        self.assertFalse(result.decision.approved)
        self.assertEqual(
            result.decision.violations,
            ("Hermes 거부: strategy rejected",),
        )
        self.assertEqual(calls, ["advisor", "risk"])
        self.assertEqual(len(self.ledger.recent_risk_decisions()), 1)

    def test_hunter_advisor_rejection_is_audited_but_non_blocking(self) -> None:
        statuses: list[tuple[str | None, str | None]] = []

        class Advisor:
            def advise(self, signal, context, review=None):  # type: ignore[no-untyped-def]
                return TradeAdvice(
                    approved=False,
                    rationale="거래량 추가 확인",
                    veto_codes=("LIQUIDITY_TOO_THIN",),
                )

        class RemoteRisk:
            def evaluate(self, signal, context):  # type: ignore[no-untyped-def]
                statuses.append((context.advisor_status, context.advisor_rationale))
                return RiskManager(RiskLimits()).evaluate(signal, context)

        service = PaperTradingService(
            ledger=self.ledger,
            risk_manager=RemoteRisk(),  # type: ignore[arg-type]
            advisor=Advisor(),
        )

        result = service.submit(
            TradeSignal(
                signal_id="hunter-advisory-reject",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(70000),
                quantity=Decimal(1),
                reason="hermes Hunter momentum reclaim",
            ),
            now=self.now,
        )

        self.assertTrue(result.decision.approved)
        self.assertIsNotNone(result.fill)
        self.assertEqual(
            statuses,
            [("advisory-rejected", "거래량 추가 확인")],
        )
        self.assertEqual(self.ledger.recent_risk_decisions()[0]["violations"], [])

    def test_advisor_veto_is_final_for_the_same_signal(self) -> None:
        verdicts = [False, True, True]
        calls: list[str] = []

        class Advisor:
            def advise(self, signal, context, review=None):  # type: ignore[no-untyped-def]
                calls.append(signal.signal_id)
                approved = verdicts[len(calls) - 1]
                return TradeAdvice(
                    approved=approved,
                    rationale="유동성 부족" if not approved else "승인",
                )

        service = PaperTradingService(
            ledger=self.ledger,
            risk_manager=RiskManager(RiskLimits()),
            advisor=Advisor(),
        )

        def buy(signal_id: str):  # type: ignore[no-untyped-def]
            return service.submit(
                TradeSignal(
                    signal_id=signal_id,
                    symbol="005930",
                    side=Side.BUY,
                    reference_price=Decimal(70000),
                    quantity=Decimal(1),
                    reason="hermes-experimental v2.3 references=strict-pass",
                ),
                now=self.now,
            )

        first = buy("hermes:entry:2026-08-12")
        second = buy("hermes:entry:2026-08-12")
        third = buy("hermes:entry:2026-08-12")
        next_signal = buy("hermes:entry:2026-08-13")

        self.assertFalse(first.decision.approved)
        self.assertEqual(first.decision.violations, ("Hermes 거부: 유동성 부족",))
        for repeated in (second, third):
            self.assertFalse(repeated.decision.approved)
            self.assertIsNone(repeated.fill)
            self.assertEqual(
                repeated.decision.violations,
                ("Hermes 거부: 이전 거부 유지 — 유동성 부족",),
            )
        self.assertEqual(
            calls, ["hermes:entry:2026-08-12", "hermes:entry:2026-08-13"]
        )
        self.assertTrue(next_signal.decision.approved)
        self.assertIsNotNone(next_signal.fill)

    def test_rule_path_calls_configured_risk_once_without_preflight(self) -> None:
        risk_calls: list[str] = []

        class RemoteRisk:
            def evaluate(self, signal, context):  # type: ignore[no-untyped-def]
                risk_calls.append(signal.signal_id)
                return RiskManager(RiskLimits()).evaluate(signal, context)

        service = PaperTradingService(
            ledger=self.ledger,
            risk_manager=RemoteRisk(),  # type: ignore[arg-type]
        )

        result = service.submit(
            TradeSignal(
                signal_id="rule-too-large",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(710000),
                quantity=Decimal(1),
                reason="test",
            ),
            now=self.now,
        )

        self.assertFalse(result.decision.approved)
        self.assertEqual(risk_calls, ["rule-too-large"])
        self.assertEqual(len(self.ledger.recent_risk_decisions()), 1)


if __name__ == "__main__":
    unittest.main()
