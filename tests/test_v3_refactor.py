from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Self
from unittest.mock import patch
from zoneinfo import ZoneInfo

from toss_trader.advisor import (
    hermes_market_review,
    parse_hermes_trade_advice,
)
from toss_trader.automation import HermesAnalysis
from toss_trader.client import HttpRequest, HttpResponse, TossClient
from toss_trader.errors import TossApiError
from toss_trader.execution import PaperTradingService, TradeAdvice
from toss_trader.llm import (
    AnthropicAnalyzer,
    GeminiAnalyzer,
    MultiProviderAnalyzer,
    build_analyzer_from_env,
)
from toss_trader.models import Candle, Side, TradeSignal, V2PositionPlan
from toss_trader.official_data import OfficialDataRepository
from toss_trader.paper import PaperLedger
from toss_trader.risk import RiskLimits, RiskManager
from toss_trader.setup_screening import (
    FlowObservation,
    OfficialSetupContextFactory,
    PositionSizingPolicy,
    SetupType,
    evaluate_price_setups,
    position_size_reference,
    summarize_flow,
)
from toss_trader.v2_engine import (
    default_exit_targets,
    pullback_invalidated,
    ratchet_position_plan,
    target_touched,
    time_stop_triggered,
)

SEOUL = ZoneInfo("Asia/Seoul")


def _daily_candle(
    day: date,
    *,
    open_p: int | Decimal,
    high_p: int | Decimal,
    low_p: int | Decimal,
    close_p: int | Decimal,
    volume: int | Decimal = 1000,
    symbol: str = "005930",
) -> Candle:
    return Candle(
        symbol=symbol,
        interval="1d",
        timestamp=datetime(day.year, day.month, day.day, 15, 30, tzinfo=SEOUL),
        open_price=Decimal(open_p),
        high_price=Decimal(high_p),
        low_price=Decimal(low_p),
        close_price=Decimal(close_p),
        volume=Decimal(volume),
        currency="KRW",
    )


def _minute_candle(
    ts: datetime,
    *,
    open_p: str | Decimal,
    high_p: str | Decimal | None = None,
    low_p: str | Decimal | None = None,
    close_p: str | Decimal | None = None,
    volume: str | Decimal = "100",
    symbol: str = "005930",
) -> Candle:
    op = Decimal(open_p)
    cl = Decimal(close_p) if close_p is not None else op
    hi = Decimal(high_p) if high_p is not None else max(op, cl)
    lo = Decimal(low_p) if low_p is not None else min(op, cl)
    return Candle(
        symbol=symbol,
        interval="1m",
        timestamp=ts,
        open_price=op,
        high_price=hi,
        low_price=lo,
        close_price=cl,
        volume=Decimal(volume),
        currency="KRW",
    )


class FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class V3FlowAndEventGateTest(unittest.TestCase):
    def test_summarize_flow_returns_none_on_missing_session_gap_instead_of_raising(
        self,
    ) -> None:
        decision_at = datetime(2026, 12, 1, 9, 5, tzinfo=SEOUL)
        # Missing session_index=102 (gap between 101 and 103)
        observations = tuple(
            FlowObservation(
                symbol="288980",
                session_index=idx,
                session_date=date(2026, 11, 20) + timedelta(days=offset),
                available_at=datetime(2026, 11, 20, 18, 30, tzinfo=SEOUL)
                + timedelta(days=offset),
                foreign_net_buy=Decimal(100),
                institutional_net_buy=Decimal(50),
                trading_value=Decimal(10000),
            )
            for offset, idx in enumerate((100, 101, 103, 104, 105, 106))
        )
        result = summarize_flow(
            observations,
            symbol="288980",
            signal_session=date(2026, 11, 30),
            decision_at=decision_at,
        )
        self.assertIsNone(result)

    def test_ir_preannouncement_does_not_block_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/market.db"
            repo = OfficialDataRepository(path)
            repo.record_coverage(
                dataset="events",
                start=date(2026, 8, 1),
                end=date(2026, 8, 26),
                completed_at="2026-08-26T00:00:00+00:00",
                source="opendart:list",
                row_count=1,
            )
            repo.upsert_events(
                [
                    {
                        "symbol": "028260",
                        "corp_code": "00126380",
                        "receipt_no": "20260825000001",
                        "receipt_date": "2026-08-25",
                        "report_name": "기업설명회(IR)개최(안내공시)",
                        "available_at": "2026-08-25T16:00:00+09:00",
                        "blocked_through": "2026-08-28T09:00:00+09:00",
                        "is_entry_blocking": 0,
                        "is_preannounced": 1,
                        "scheduled_for": None,
                        "source": "opendart:list",
                        "retrieved_at": "2026-08-25T08:00:00+00:00",
                        "payload_hash": "ir-event",
                    }
                ]
            )
            repo.close()

            context = OfficialSetupContextFactory(path)(
                "028260",
                date(2026, 8, 25),
                datetime(2026, 8, 26, 9, 5, tzinfo=SEOUL),
                False,
            )
            self.assertFalse(context.event_imminent)


class V3SmartExitAndDynamicHeatTest(unittest.TestCase):
    def test_ratchet_locks_breakeven_and_drops_open_heat_to_zero(self) -> None:
        opened_at = datetime(2026, 11, 1, 9, 5, tzinfo=SEOUL)
        plan = V2PositionPlan(
            symbol="005930",
            cluster_id="전기전자",
            setup_session=date(2026, 10, 31),
            setups=("pullback",),
            quantity=Decimal(5),
            entry_price=Decimal(10000),
            stop_price=Decimal(9500),  # risk = 500
            planned_heat=Decimal(2600),
            ma50=Decimal(9800),
            signal_close=Decimal(10000),
            opened_at=opened_at,
            target_price=Decimal(11000),
            high_water_mark=Decimal(10000),
            atr14=Decimal(300),
            max_hold_sessions=20,
        )
        self.assertEqual(plan.current_open_heat, Decimal(2600))

        # Reach +1.5R (10750) -> breakeven stop = 10030, open heat = 0!
        bars_1_5r = [
            _minute_candle(
                datetime(2026, 11, 2, 9, 5, tzinfo=SEOUL),
                open_p="10600",
                high_p="10800",
                low_p="10550",
                close_p="10750",
            )
        ]
        at_be = ratchet_position_plan(plan, bars=bars_1_5r)
        self.assertEqual(at_be.high_water_mark, Decimal(10800))
        self.assertEqual(at_be.trailing_stop_price, Decimal("10030.000"))
        self.assertEqual(at_be.current_open_heat, Decimal(0))

        # Reach +2.0R (11000) -> trailing stop = 11000 - max(2.0*300, 6%*11000=660) = 10340
        bars_2r = [
            _minute_candle(
                datetime(2026, 11, 3, 9, 5, tzinfo=SEOUL),
                open_p="10900",
                high_p="11000",
                low_p="10800",
                close_p="10950",
            )
        ]
        at_2r = ratchet_position_plan(at_be, bars=bars_2r)
        self.assertEqual(at_2r.high_water_mark, Decimal(11000))
        self.assertEqual(at_2r.trailing_stop_price, Decimal("10340.00"))
        self.assertEqual(at_2r.current_open_heat, Decimal(0))

        # Pullback never lowers HWM or trailing stop
        bars_pullback = [
            _minute_candle(
                datetime(2026, 11, 4, 9, 5, tzinfo=SEOUL),
                open_p="10700",
                high_p="10750",
                low_p="10650",
                close_p="10700",
            )
        ]
        after_pullback = ratchet_position_plan(at_2r, bars=bars_pullback)
        self.assertEqual(after_pullback, at_2r)

    def test_time_stop_exits_stagnant_positions_but_keeps_strong_winners(self) -> None:
        plan = V2PositionPlan(
            symbol="054940",
            cluster_id="건설업",
            setup_session=date(2026, 10, 1),
            setups=("oversold-reversal",),
            quantity=Decimal(5),
            entry_price=Decimal(10000),
            stop_price=Decimal(9500),
            planned_heat=Decimal(2600),
            ma50=Decimal(10500),
            signal_close=Decimal(10000),
            opened_at=datetime(2026, 10, 2, 9, 5, tzinfo=SEOUL),
            max_hold_sessions=12,
        )
        # Before max_hold: False
        self.assertFalse(
            time_stop_triggered(plan, elapsed_sessions=11, latest_close=Decimal(10100))
        )
        # At max_hold and below +1R (10500): True (exit dead money!)
        self.assertTrue(
            time_stop_triggered(plan, elapsed_sessions=12, latest_close=Decimal(10100))
        )
        # At max_hold but strong winner (>= +1R): False (let trailing stop manage it)
        self.assertFalse(
            time_stop_triggered(plan, elapsed_sessions=12, latest_close=Decimal(10800))
        )

    def test_target_touched_and_dynamic_ma50_and_sqlite_roundtrip(self) -> None:
        target, max_hold = default_exit_targets(
            (SetupType.BREAKOUT,),
            entry_price=Decimal(10000),
            stop_price=Decimal(9500),
        )
        self.assertEqual(target, Decimal("11750.0"))
        self.assertEqual(max_hold, 20)
        self.assertTrue(
            target_touched(bar_high=Decimal(11750), target_price=target)
        )
        self.assertFalse(
            target_touched(bar_high=Decimal(11700), target_price=target)
        )

        ledger = PaperLedger(":memory:", portfolio_id="rule")
        plan = V2PositionPlan(
            symbol="005930",
            cluster_id="전기전자",
            setup_session=date(2026, 11, 1),
            setups=("pullback",),
            quantity=Decimal(3),
            entry_price=Decimal(10000),
            stop_price=Decimal(9500),
            planned_heat=Decimal(1600),
            ma50=Decimal(9600),
            signal_close=Decimal(10000),
            opened_at=datetime(2026, 11, 2, 9, 5, tzinfo=SEOUL),
            target_price=Decimal(11000),
            high_water_mark=Decimal(10000),
            atr14=Decimal(300),
            max_hold_sessions=20,
        )
        ledger.upsert_v2_position_plan(plan)
        ledger.update_v2_position_plan_tracking(
            "005930",
            high_water_mark=Decimal(10800),
            trailing_stop_price=Decimal(10400),
        )
        loaded = ledger.v2_position_plan("005930")
        assert loaded is not None
        self.assertEqual(loaded.target_price, Decimal(11000))
        self.assertEqual(loaded.high_water_mark, Decimal(10800))
        self.assertEqual(loaded.trailing_stop_price, Decimal(10400))
        self.assertEqual(loaded.atr14, Decimal(300))
        self.assertEqual(loaded.max_hold_sessions, 20)
        self.assertEqual(loaded.current_open_heat, Decimal(0))
        self.assertIsNone(loaded.exit_evaluated_through)

        evaluated = datetime(2026, 11, 2, 10, 5, tzinfo=SEOUL)
        ledger.update_v2_position_plan_tracking(
            "005930",
            high_water_mark=Decimal(10800),
            trailing_stop_price=Decimal(10400),
            evaluated_through=evaluated,
        )
        # A tracking update without a watermark keeps the stored one.
        ledger.update_v2_position_plan_tracking(
            "005930",
            high_water_mark=Decimal(10900),
            trailing_stop_price=Decimal(10400),
        )
        watermarked = ledger.v2_position_plan("005930")
        assert watermarked is not None
        self.assertEqual(watermarked.exit_evaluated_through, evaluated)
        self.assertEqual(
            ledger.v2_position_plans()["005930"].exit_evaluated_through, evaluated
        )

        # Dynamic MA50 invalidates pullback when rising MA50 is breached
        from toss_trader.v2_engine import ArmedTradePlan

        armed = ArmedTradePlan(
            symbol="005930",
            quantity=Decimal(3),
            execution_reference=Decimal(10000),
            entry_price=Decimal(10000),
            stop_price=Decimal(9500),
            planned_heat=Decimal(1600),
            setups=(SetupType.PULLBACK,),
            setup_session=date(2026, 11, 1),
            ma50=Decimal(9600),
            signal_close=Decimal(10000),
        )
        self.assertFalse(
            pullback_invalidated(
                armed, close_price=Decimal(10100), current_ma50=Decimal(10000)
            )
        )
        self.assertTrue(
            pullback_invalidated(
                armed, close_price=Decimal(10100), current_ma50=Decimal(10200)
            )
        )
        ledger.close()

    def test_sell_exit_never_blocked_by_advisor_failure_and_buy_scales_quantity(
        self,
    ) -> None:
        class FailingOnSellScalingOnBuyAdvisor:
            def advise(self, signal, context, review=None) -> TradeAdvice:
                del context, review
                if signal.side is Side.SELL:
                    raise RuntimeError("LLM timeout")
                return TradeAdvice(
                    approved=True,
                    rationale="강한 돌파와 수급 동조",
                    conviction="high",
                    size_multiplier=Decimal("1.5"),
                )

        ledger = PaperLedger(":memory:", portfolio_id="hermes")
        service = PaperTradingService(
            ledger=ledger,
            risk_manager=RiskManager(RiskLimits()),
            initial_cash=Decimal(1_000_000),
            advisor=FailingOnSellScalingOnBuyAdvisor(),
        )
        now = datetime(2026, 11, 2, 9, 10, tzinfo=SEOUL)
        buy_res = service.submit(
            TradeSignal(
                signal_id="buy-1",
                symbol="005930",
                side=Side.BUY,
                reference_price=Decimal(10000),
                quantity=Decimal(4),
                reason="hermes-experimental v2.3 references=strict-pass",
            ),
            now=now,
        )
        self.assertTrue(buy_res.decision.approved)
        assert buy_res.fill is not None
        # 4 * 1.5 = 6 shares!
        self.assertEqual(buy_res.fill.quantity, Decimal(6))

        # SELL must succeed even though advisor raises RuntimeError!
        sell_res = service.submit(
            TradeSignal(
                signal_id="sell-1",
                symbol="005930",
                side=Side.SELL,
                reference_price=Decimal(9500),
                quantity=Decimal(6),
                reason="setup-v2.3 hard-stop",
            ),
            now=now + timedelta(minutes=5),
        )
        self.assertTrue(sell_res.decision.approved)
        self.assertIsNotNone(sell_res.fill)
        ledger.close()


class V3BreakoutAndSizingTest(unittest.TestCase):
    def test_detects_20d_breakout_with_volume_surge(self) -> None:
        base_day = date(2026, 1, 1)
        candles = [
            _daily_candle(
                base_day + timedelta(days=i),
                open_p=100,
                high_p=105,
                low_p=98,
                close_p=102,
                volume=1000,
            )
            for i in range(199)
        ]
        # 200th bar breaks above 20d high (105) with 1.8x volume
        candles.append(
            _daily_candle(
                base_day + timedelta(days=199),
                open_p=104,
                high_p=112,
                low_p=103,
                close_p=110,
                volume=1800,
            )
        )
        evidence = evaluate_price_setups(candles)
        self.assertIn(SetupType.BREAKOUT, evidence.setups)

    def test_smart_one_lot_guard_allows_bluechip_within_tolerance(self) -> None:
        # 1M equity, 1.5% risk = 15,000; 1.8*ATR=18,000 <= 1.5 * 15,000 (22,500)
        sizing = position_size_reference(
            symbol="068270",
            equity=Decimal(1_000_000),
            reference_price=Decimal(200_000),
            stop_price=Decimal(182_000),
            atr=Decimal(10_000),
            available_cash=Decimal(1_000_000),
            current_open_heat=Decimal(0),
            current_cluster_heat=Decimal(0),
            policy=PositionSizingPolicy(),
        )
        self.assertTrue(sizing.approved)
        self.assertEqual(sizing.quantity, Decimal(1))


class V3MultiLlmAndAdvisorTest(unittest.TestCase):
    def test_anthropic_and_gemini_analyzers_and_fallback(self) -> None:
        captured_requests: list[object] = []

        def fake_urlopen(request, timeout=None):
            captured_requests.append(request)
            if "anthropic.com" in request.full_url:
                return FakeHttpResponse(
                    {
                        "model": "claude-sonnet-5-5",
                        "content": [{"type": "text", "text": '{"approved":true}'}],
                        "usage": {"input_tokens": 120, "output_tokens": 30},
                    }
                )
            return FakeHttpResponse(
                {
                    "candidates": [
                        {"content": {"parts": [{"text": '{"approved":true}'}]}}
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 90,
                        "candidatesTokenCount": 25,
                        "totalTokenCount": 115,
                    },
                }
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            claude = AnthropicAnalyzer(
                api_key="sk-ant-" + "x" * 20,
                system_prompt="test",
            )
            res_c = claude.analyze({"a": 1})
            self.assertEqual(res_c.content, '{"approved":true}')
            self.assertEqual(res_c.total_tokens, 150)

            gemini = GeminiAnalyzer(
                api_key="AIza" + "y" * 20,
                system_prompt="test",
                json_mode=True,
            )
            res_g = gemini.analyze({"a": 1})
            self.assertEqual(res_g.content, '{"approved":true}')
            self.assertEqual(res_g.total_tokens, 115)

        # Ensure Gemini key is passed in header, never in URL!
        gemini_req = captured_requests[1]
        self.assertNotIn("key=", gemini_req.full_url)
        self.assertIn("X-goog-api-key", dict(gemini_req.header_items()))

    def test_gemini_thinking_level_is_opt_in_and_empty_text_names_the_cause(
        self,
    ) -> None:
        bodies: list[dict] = []
        payloads = [
            {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
            {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
            # 2026-12 daily panel: gemini-4-neon spent 8192 tokens thinking.
            {
                "candidates": [{"finishReason": "MAX_TOKENS", "content": {}}],
                "usageMetadata": {"thoughtsTokenCount": 8192},
            },
            {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": "x", "thought": True}]},
                    }
                ]
            },
        ]

        def fake_urlopen(request, timeout=None):
            del timeout
            bodies.append(json.loads(request.data))
            return FakeHttpResponse(payloads[len(bodies) - 1])

        key = "AIza" + "y" * 20
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            GeminiAnalyzer(api_key=key, system_prompt="t").complete("p")
            capped = GeminiAnalyzer(
                api_key=key, system_prompt="t", thinking_level="low"
            )
            capped.complete("p")
            for _ in range(2):
                with self.assertRaisesRegex(
                    RuntimeError, r"no text \(finishReason=MAX_TOKENS\)"
                ):
                    capped.complete("p")

        self.assertNotIn("thinkingConfig", bodies[0]["generationConfig"])
        self.assertEqual(
            bodies[1]["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "low"},
        )
        with self.assertRaises(ValueError):
            GeminiAnalyzer(api_key=key, system_prompt="t", thinking_level="none")

    def test_multi_provider_falls_back_from_primary_to_secondary(self) -> None:
        class Broken:
            def analyze(self, cycle: dict) -> HermesAnalysis:
                del cycle
                raise RuntimeError("primary down")

        class Working:
            def analyze(self, cycle: dict) -> HermesAnalysis:
                del cycle
                return HermesAnalysis(content="fallback ok", total_tokens=42)

        multi = MultiProviderAnalyzer([Broken(), Working()])
        result = multi.analyze({"test": True})
        self.assertEqual(result.content, "fallback ok")
        self.assertEqual(result.total_tokens, 42)

    def test_build_analyzer_from_env_prioritizes_anthropic_then_gemini(self) -> None:
        analyzer = build_analyzer_from_env(
            system_prompt="test",
            env={
                "ANTHROPIC_API_KEY": "sk-ant-" + "a" * 20,
                "GEMINI_API_KEY": "AIza" + "b" * 20,
            },
        )
        self.assertIsInstance(analyzer, MultiProviderAnalyzer)

    def test_parse_advice_extracts_conviction_and_clamps_multiplier(self) -> None:
        advice, _ = parse_hermes_trade_advice(
            "분석 결과입니다:\n"
            + json.dumps(
                {
                    "approved": True,
                    "conviction": "high",
                    "sizeMultiplier": 2.5,
                    "rationale": "강한 돌파 확인",
                    "vetoCodes": [],
                    "evidence": {},
                }
            )
            + "\n이상입니다.",
            signal_reason="hermes-experimental v2.3 references=strict-pass",
        )
        self.assertTrue(advice.approved)
        self.assertEqual(advice.conviction, "high")
        self.assertEqual(advice.size_multiplier, Decimal("1.5"))

    def test_market_regime_risk_on_blocks_when_benchmark_below_ma20(self) -> None:
        from toss_trader.v2_runtime import OfficialV2CycleStrategy

        class StubRepo:
            def __init__(self, closes: list[int]) -> None:
                base = date(2026, 10, 1)
                self._bars = [
                    _daily_candle(
                        base + timedelta(days=i),
                        open_p=c,
                        high_p=c,
                        low_p=c,
                        close_p=c,
                        symbol="069500",
                    )
                    for i, c in enumerate(closes)
                ]

            def latest_candles(self, symbol: str, interval: str, *, limit: int):
                del interval, limit
                return self._bars if symbol == "069500" else []

        now = datetime(2026, 12, 3, 9, 5, tzinfo=SEOUL)
        bear = OfficialV2CycleStrategy(
            StubRepo([100] * 19 + [90]),  # type: ignore[arg-type]
            context_factory=lambda *a: None,  # type: ignore[arg-type,return-value]
        )
        bull = OfficialV2CycleStrategy(
            StubRepo([100] * 19 + [105]),  # type: ignore[arg-type]
            context_factory=lambda *a: None,  # type: ignore[arg-type,return-value]
        )
        self.assertFalse(bear.market_regime_risk_on(now=now))
        self.assertTrue(bull.market_regime_risk_on(now=now))

    def test_daily_token_usage_and_closing_briefing_footer(self) -> None:
        from toss_trader.automation import _append_daily_panel_footer

        ledger = PaperLedger(":memory:", portfolio_id="rule")
        now = datetime(2026, 12, 3, 15, 45, tzinfo=SEOUL)
        ledger.enqueue_daily_panel(
            panel_id="panel-1",
            execution_id="exec-1",
            context={
                "briefing": {"kind": "close"},
                "sessionAccountingV1": {
                    "portfolios": {
                        "rule": {
                            "cash": "831200",
                            "equity": "979126",
                            "openPositionCount": 8,
                        },
                        "hermes": {
                            "cash": "642100",
                            "equity": "905757",
                            "openPositionCount": 5,
                        },
                    }
                },
            },
            queued_at=now,
        )
        ledger.record_daily_panel_opinion(
            panel_id="panel-1",
            stage="independent:gpt",
            role="quant analyst",
            provider="cursor-agent",
            model="gpt-5.6-sol-high-fast",
            content="quant ok",
            started_at=now,
            finished_at=now,
            prompt_tokens=8000,
            completion_tokens=1000,
            total_tokens=9000,
        )
        ledger.record_daily_panel_opinion(
            panel_id="panel-1",
            stage="judge:hermes",
            role="final judge",
            provider="anthropic",
            model="claude-opus-5-5",
            content="[오늘 결론] 요약",
            started_at=now,
            finished_at=now,
            prompt_tokens=10000,
            completion_tokens=2000,
            total_tokens=12000,
        )
        ledger.record_automation_run(
            run_type="hermes_trade",
            status="succeeded",
            stage="decision",
            started_at=now,
            finished_at=now,
            prompt_tokens=4000,
            completion_tokens=500,
            total_tokens=4500,
        )

        text = _append_daily_panel_footer(
            "[오늘 결론] 요약",
            panel_id="panel-1",
            ledger=ledger,
            now=now,
        )
        self.assertIn("[오늘 토큰 사용량]", text)
        self.assertIn("총 25,500 tok", text)
        self.assertIn("cursor-agent/gpt-5.6-sol-high-fast: 9,000 tok (1회, Cursor CLI)", text)
        self.assertIn("anthropic/claude-opus-5-5: 12,000 tok (1회, ~$0.3000)", text)
        self.assertIn("hermes_trade: 4,500 tok (1회)", text)
        self.assertIn("[모의 계좌 잔액]", text)
        self.assertIn("Rule: 총자산 979,126원 / 현금 831,200원 (보유 8종목)", text)
        self.assertIn("Hermes: 총자산 905,757원 / 현금 642,100원 (보유 5종목)", text)
        ledger.close()

    def test_gemini_decision_trade_and_momentum_analyzers(self) -> None:
        from toss_trader.advisor import (
            GeminiDecisionMomentumAnalyzer,
            GeminiDecisionTradeAnalyzer,
        )
        from toss_trader.llm import DecisionResult, GeminiDecisionClient

        class FakeDecisionClient:
            def __init__(self, answers: dict) -> None:
                self._answers = answers

            def decide(self, *, input_text: str, questions: dict) -> DecisionResult:
                del input_text, questions
                return DecisionResult(
                    answers=self._answers,
                    model="gemini-decision-1",
                    prompt_tokens=650,
                    completion_tokens=0,
                    total_tokens=650,
                )

        trade_analyzer = GeminiDecisionTradeAnalyzer(
            FakeDecisionClient(
                {
                    "approve_entry": {"noul": 0.85, "confidence": 0.85},
                    "conviction": {
                        "choice": "high",
                        "probabilities": {"low": 0.1, "medium": 0.3, "high": 0.6},
                    },
                    "veto_code": {"choice": "NONE", "confidence": 0.9},
                }
            )  # type: ignore[arg-type]
        )
        res = trade_analyzer.analyze(
            {"signal": {"symbol": "068270", "reason": "hermes-experimental v2.3"}}
        )
        self.assertEqual(res.completion_tokens, 0)
        self.assertEqual(res.total_tokens, 650)
        advice, _ = parse_hermes_trade_advice(
            res.content, signal_reason="hermes-experimental v2.3"
        )
        self.assertTrue(advice.approved)
        self.assertEqual(advice.conviction, "high")
        self.assertEqual(advice.size_multiplier, Decimal("1.25"))

        mom_analyzer = GeminiDecisionMomentumAnalyzer(
            FakeDecisionClient(
                {
                    "v_068270": {"choice": "approve", "confidence": 0.88},
                    "v_005930": {"choice": "watch", "confidence": 0.62},
                }
            )  # type: ignore[arg-type]
        )
        mom_res = mom_analyzer.analyze(
            {
                "candidates": [
                    {"symbol": "068270", "name": "셀트리온"},
                    {"symbol": "005930", "name": "삼성전자"},
                ]
            }
        )
        parsed = json.loads(mom_res.content)["decisions"]
        self.assertEqual(parsed[0]["verdict"], "approve")
        self.assertEqual(parsed[1]["verdict"], "watch")

        # Verify GeminiDecisionClient sends x-goog-api-key header (not URL query)
        captured = []

        def fake_urlopen(request, timeout=None):
            del timeout
            captured.append(request)
            return FakeHttpResponse(
                {
                    "answers": {"q": {"noul": 0.9}},
                    "usage": {"total_input_tokens": 100, "total_output_tokens": 0, "total_tokens": 100},
                }
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client = GeminiDecisionClient(api_key="AIza" + "z" * 20)
            dec = client.decide(input_text="hi", questions={"q": {"type": "noul", "instructions": "ok?"}})
            self.assertEqual(dec.total_tokens, 100)
            self.assertEqual(dec.completion_tokens, 0)
        self.assertNotIn("key=", captured[0].full_url)
        self.assertTrue(captured[0].full_url.endswith("/v1beta/decisions"))

    def test_market_review_sets_observed_at_and_daily_5m_baseline_at_open(self) -> None:
        from toss_trader.v2_engine import ArmedTradePlan

        now = datetime(2026, 12, 3, 9, 5, tzinfo=SEOUL)
        daily = [
            _daily_candle(
                date(2026, 12, 2),
                open_p=10000,
                high_p=10500,
                low_p=9900,
                close_p=10000,
                volume=78000,
            )
        ]
        minutes = [
            _minute_candle(
                datetime(2026, 12, 3, 9, m, tzinfo=SEOUL),
                open_p="10000",
                volume="500",
            )
            for m in range(1, 6)
        ]
        plan = ArmedTradePlan(
            symbol="005930",
            quantity=Decimal(5),
            execution_reference=Decimal(10000),
            entry_price=Decimal(10005),
            stop_price=Decimal(9500),
            planned_heat=Decimal(2600),
            setups=(SetupType.PULLBACK,),
            setup_session=date(2026, 12, 2),
            ma50=Decimal(9800),
            signal_close=Decimal(10000),
            target_price=Decimal(11015),
        )
        review = hermes_market_review(
            daily=daily, minutes=minutes, plan=plan, observed_at=now
        )
        self.assertEqual(review["observedAt"], now.isoformat())
        self.assertEqual(review["plan"]["targetPrice"], "11015")
        liq = review["liquidity"]
        self.assertIsNone(liq["previous5mAverageTradingValue"])
        self.assertEqual(liq["dailyAverage5mTradingValue"], "10000000")

    def test_toss_client_retries_two_401_token_revocations(self) -> None:
        calls = {"token": 0, "api": 0}

        class FlakyAuthTransport:
            def send(self, request: HttpRequest, timeout: float) -> HttpResponse:
                del timeout
                if request.url.endswith("/oauth2/token"):
                    calls["token"] += 1
                    return HttpResponse(
                        status=200,
                        headers={},
                        body=json.dumps(
                            {"access_token": f"tok-{calls['token']}", "expires_in": 300}
                        ).encode(),
                    )
                calls["api"] += 1
                if calls["api"] <= 2:
                    return HttpResponse(
                        status=401,
                        headers={},
                        body=b'{"code":"token-revoked","message":"revoked"}',
                    )
                return HttpResponse(
                    status=200,
                    headers={},
                    body=b'{"result":[{"symbol":"005930","price":50000}]}',
                )

        sleeps: list[float] = []
        client = TossClient(
            client_id="cid",
            client_secret="csec",
            transport=FlakyAuthTransport(),
            sleeper=sleeps.append,
            jitter=lambda: 0.0,
        )
        prices = client.prices(["005930"])
        self.assertEqual(len(prices), 1)
        self.assertEqual(calls["token"], 3)
        self.assertEqual(calls["api"], 3)
        self.assertEqual(sleeps, [0.35])

    def test_toss_client_outlasts_a_token_revocation_race(self) -> None:
        # 2026-12-15 11:50: the 1m and 1d cycles kept revoking each other's
        # token and the third 401 failed the Rule 1d run.
        calls = {"token": 0, "api": 0}
        revoked_responses = {"count": 4}

        class RacingTransport:
            def send(self, request: HttpRequest, timeout: float) -> HttpResponse:
                del timeout
                if request.url.endswith("/oauth2/token"):
                    calls["token"] += 1
                    return HttpResponse(
                        status=200,
                        headers={},
                        body=json.dumps(
                            {"access_token": f"tok-{calls['token']}", "expires_in": 300}
                        ).encode(),
                    )
                calls["api"] += 1
                if calls["api"] <= revoked_responses["count"]:
                    return HttpResponse(
                        status=401,
                        headers={},
                        body=b'{"code":"token-revoked","message":"revoked"}',
                    )
                return HttpResponse(
                    status=200,
                    headers={},
                    body=b'{"result":[{"symbol":"005930","price":50000}]}',
                )

        sleeps: list[float] = []
        client = TossClient(
            client_id="cid",
            client_secret="csec",
            transport=RacingTransport(),
            sleeper=sleeps.append,
            jitter=lambda: 1.0,
        )
        self.assertEqual(len(client.prices(["005930"])), 1)
        self.assertEqual(calls["api"], 5)
        self.assertEqual(sleeps, [0.35 * 1.5, 1.0 * 1.5, 2.5 * 1.5])

        calls.update(token=0, api=0)
        revoked_responses["count"] = 5
        with self.assertRaises(TossApiError) as raised:
            client.prices(["005930"])
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(calls["api"], 5)


if __name__ == "__main__":
    unittest.main()
