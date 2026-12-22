import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from typing import Self
from unittest.mock import patch

from toss_trader.automation import (
    MARKET_SCAN_SYSTEM_PROMPT,
    AlertmanagerReporter,
    AutomationBusy,
    AutomationRunLog,
    DailyAutomation,
    HermesAnalysis,
    HermesAnalyzer,
    IntradayPaperAutomation,
    MarketScanAutomation,
    PaperCycleProcess,
    PaperPortfolioProcess,
    WorkflowTaskService,
    _compact_intraday_review,
    _comparison_payload,
    _hourly_market_payload,
    automation_response,
    paper_cycle_notice,
)
from toss_trader.calendar import MarketSession
from toss_trader.paper import PaperLedger


def _hourly_cycle(
    *,
    portfolio_id: str,
    reason: str,
    symbol_move: str = "0.0500",
) -> dict[str, object]:
    return {
        "portfolioId": portfolio_id,
        "summary": {
            "symbols": 1,
            "signals": 0,
            "fills": 0,
            "skipped": 1,
            "failed": 0,
        },
        "consecutiveApiErrors": 0,
        "marketContext": {
            "status": "ok",
            "businessDate": "2026-08-26",
            "observedAt": "2026-08-26T11:03:00+09:00",
            "benchmarks": [
                {
                    "symbol": "069500",
                    "name": "KODEX 200",
                    "coverage": "session-1m",
                    "vsOpen": "0.0100",
                }
            ],
            "symbols": [
                {
                    "symbol": "005930",
                    "name": "삼성전자",
                    "coverage": "session-1m",
                    "vsOpen": symbol_move,
                }
            ],
        },
        "intradayReview": {
            "cycles": 25,
            "symbols": 1,
            "buyFills": 0,
            "sellFills": 0,
            "lastReasons": {reason: 1},
            "reasonClasses": {"normal-rejection": 1},
            "symbolsDetail": [
                {
                    "symbol": "005930",
                    "firstReason": "setup-v2:waiting:first-session-bar",
                    "lastReason": reason,
                    "reasonClass": "normal-rejection",
                    "transitionCount": 1,
                    "buyFills": 0,
                    "sellFills": 0,
                    "armRejectDetail": None,
                    "armRejectAt": None,
                }
            ],
        },
    }


class WorkflowTaskServiceTest(unittest.TestCase):
    def test_hourly_watch_queues_new_anomaly_dedupes_and_stores_hermes_tokens(
        self,
    ) -> None:
        now = datetime(2026, 8, 26, 2, 3, tzinfo=UTC)
        reports: list[dict[str, object]] = []

        class StubReporter:
            def report(self, value: dict[str, object]) -> dict[str, object]:
                reports.append(value)
                return {"accepted": True}

        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/paper.db"

            def audit(run: AutomationRunLog) -> str:
                ledger = PaperLedger(path)
                try:
                    return ledger.record_automation_run(
                        run_type=run.run_type,
                        status=run.status,
                        stage=run.stage,
                        started_at=run.started_at,
                        finished_at=run.finished_at,
                        prompt_tokens=run.prompt_tokens,
                        completion_tokens=run.completion_tokens,
                        total_tokens=run.total_tokens,
                        error=run.error,
                        details=run.details,
                    )
                finally:
                    ledger.close()

            service = WorkflowTaskService(
                paper=None,  # type: ignore[arg-type]
                market_scan=None,  # type: ignore[arg-type]
                market_analyzer=None,  # type: ignore[arg-type]
                daily_analyzer=None,  # type: ignore[arg-type]
                market_reporter=StubReporter(),
                paper_reporter=StubReporter(),
                daily_reporter=StubReporter(),
                failure_reporter=StubReporter(),
                hourly_reporter=StubReporter(),
                panel_ledger=lambda: PaperLedger(path),
                audit=audit,
                clock=lambda: now,
            )
            payload = {
                "observedAt": "2026-08-26T11:03:00+09:00",
                "rule": {
                    "exitCode": 0,
                    "cycle": _hourly_cycle(
                        portfolio_id="rule",
                        reason="setup-v2:invalid-stop",
                    ),
                },
                "hermes": {
                    "exitCode": 0,
                    "cycle": _hourly_cycle(
                        portfolio_id="hermes",
                        reason="setup-v2:violation:missing-price-setup",
                    ),
                },
            }
            first = service.run(
                "/workflow/hourly-panel-enqueue",
                {**payload, "_workflow": {"executionId": "hourly-1"}},
            )
            claimed = service.run("/workflow/daily-panel-claim", {})

            self.assertTrue(first["queued"])
            self.assertGreaterEqual(first["anomalyCount"], 1)
            self.assertEqual(claimed["context"]["briefing"]["kind"], "hourly")
            self.assertTrue(
                any(
                    item["kind"] == "hindsight-review-candidate"
                    for item in claimed["context"]["cycle"]["hourlyWatchV1"][
                        "anomalies"
                    ]
                )
            )
            opinion = {
                "stage": "judge:hermes",
                "role": "hourly anomaly judge",
                "provider": "hermes",
                "model": "gpt-5.6-terra",
                "content": "[시간별 결론] 005930 사후 검토 필요",
                "startedAt": now.isoformat(),
                "finishedAt": now.isoformat(),
                "promptTokens": 100,
                "completionTokens": 20,
                "totalTokens": 120,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
            }
            completed = service.run(
                "/workflow/hourly-panel-complete",
                {"panelId": first["panelId"], "opinion": opinion},
            )
            audit(
                AutomationRunLog(
                    run_type="hourly_market_watch",
                    status="succeeded",
                    stage="shadow-fixture",
                    started_at=now,
                    finished_at=now,
                    details={
                        "businessDate": "2026-08-26",
                        "symbol": "005930",
                        "marketCutoff": "2026-08-26T11:20:00+09:00",
                        "assistant": "005930 shadow 재생 결론",
                    },
                )
            )
            second = service.run(
                "/workflow/hourly-panel-enqueue",
                {**payload, "_workflow": {"executionId": "hourly-2"}},
            )
            changed_payload = {
                "observedAt": "2026-08-26T12:03:00+09:00",
                "rule": {
                    "exitCode": 0,
                    "cycle": _hourly_cycle(
                        portfolio_id="rule",
                        symbol_move="0.0700",
                        reason="setup-v2:invalid-stop",
                    ),
                },
                "hermes": {
                    "exitCode": 0,
                    "cycle": _hourly_cycle(
                        portfolio_id="hermes",
                        symbol_move="0.0700",
                        reason="setup-v2:violation:missing-price-setup",
                    ),
                },
            }
            third = service.run(
                "/workflow/hourly-panel-enqueue",
                {
                    **changed_payload,
                    "_workflow": {"executionId": "hourly-3"},
                },
            )
            changed_claim = service.run("/workflow/daily-panel-claim", {})
            ledger = PaperLedger(path)
            try:
                token_row = ledger._connection.execute(
                    "SELECT total_tokens FROM daily_analysis_opinions "
                    "WHERE panel_id = ? AND stage = 'judge:hermes'",
                    (first["panelId"],),
                ).fetchone()
            finally:
                ledger.close()

        self.assertTrue(completed["reported"]["accepted"])
        self.assertEqual(reports[-1]["severity"], "warning")
        self.assertEqual(token_row[0], 120)
        self.assertFalse(second["queued"])
        self.assertEqual(second["reason"], "unchanged-anomaly")
        self.assertTrue(third["queued"])
        prior = changed_claim["context"]["cycle"]["hourlyWatchV1"][
            "priorHourlyReviewsV1"
        ]
        self.assertEqual(prior["included"], 2)
        self.assertEqual(prior["sameBusinessDate"], "2026-08-26")
        self.assertEqual(
            {item["conclusion"] for item in prior["items"]},
            {
                "[시간별 결론] 005930 사후 검토 필요",
                "005930 shadow 재생 결론",
            },
        )
        self.assertIn("do not restate", prior["instruction"])

    def test_hourly_watch_does_not_queue_normal_market(self) -> None:
        context = _hourly_market_payload(
            {
                "observedAt": "2026-08-26T12:03:00+09:00",
                "rule": {
                    "exitCode": 0,
                    "cycle": _hourly_cycle(
                        portfolio_id="rule",
                        symbol_move="0.0100",
                        reason="setup-v2:v2-idle",
                    ),
                },
                "hermes": {
                    "exitCode": 0,
                    "cycle": _hourly_cycle(
                        portfolio_id="hermes",
                        symbol_move="0.0100",
                        reason="setup-v2:v2-idle",
                    ),
                },
            }
        )

        self.assertEqual(context["briefing"]["kind"], "hourly")
        self.assertEqual(context["cycle"]["hourlyWatchV1"]["anomalies"], [])

    def test_hourly_watch_payload_is_bounded_and_fingerprint_ignores_detail_noise(
        self,
    ) -> None:
        rule = _hourly_cycle(
            portfolio_id="rule",
            reason="setup-v2:invalid-stop",
        )
        hermes = _hourly_cycle(
            portfolio_id="hermes",
            reason="setup-v2:invalid-stop",
        )
        symbols = []
        details = []
        for index in range(15):
            symbol = f"{index:06d}"
            symbols.append(
                {
                    "symbol": symbol,
                    "name": f"종목-{index}",
                    "coverage": "session-1m",
                    "barCount": 120,
                    "firstAt": "2026-08-26T09:01:00+09:00",
                    "lastAt": "2026-08-26T11:00:00+09:00",
                    "open": "10000",
                    "last": "10500",
                    "vsOpen": "0.0500",
                    "prevClose": "9900",
                    "vsPrevClose": "0.0606",
                }
            )
            details.append(
                {
                    "symbol": symbol,
                    "firstReason": "setup-v2:waiting:first-session-bar",
                    "lastReason": "setup-v2:invalid-stop",
                    "reasonClass": "normal-rejection",
                    "transitionCount": 2,
                    "buyFills": 0,
                    "sellFills": 0,
                    "armRejectDetail": {"stopDistance": f"0.{index:04d}"},
                    "armRejectAt": "2026-08-26T09:16:00+09:00",
                }
            )
        for cycle in (rule, hermes):
            cycle["marketContext"]["symbols"] = symbols
            cycle["intradayReview"]["symbolsDetail"] = details
        payload = {
            "observedAt": "2026-08-26T11:03:00+09:00",
            "rule": {"exitCode": 0, "cycle": rule},
            "hermes": {"exitCode": 0, "cycle": hermes},
        }

        first = _hourly_market_payload(payload)
        details[0]["armRejectDetail"] = {"stopDistance": "0.9999"}
        second = _hourly_market_payload(payload)

        self.assertLessEqual(len(json.dumps(first, ensure_ascii=False)), 24000)
        self.assertEqual(
            first["cycle"]["hourlyWatchV1"]["fingerprint"],
            second["cycle"]["hourlyWatchV1"]["fingerprint"],
        )

    def test_daily_panel_queues_records_seven_opinions_and_reports_judge(self) -> None:
        now = datetime(2026, 8, 19, 6, 40, tzinfo=UTC)
        reports: list[dict[str, object]] = []

        class StubReporter:
            def report(self, value: dict[str, object]) -> dict[str, object]:
                reports.append(value)
                return {"accepted": True}

        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/paper.db"
            service = WorkflowTaskService(
                paper=None,  # type: ignore[arg-type]
                market_scan=None,  # type: ignore[arg-type]
                market_analyzer=None,  # type: ignore[arg-type]
                daily_analyzer=None,  # type: ignore[arg-type]
                market_reporter=StubReporter(),
                paper_reporter=StubReporter(),
                daily_reporter=StubReporter(),
                failure_reporter=StubReporter(),
                panel_ledger=lambda: PaperLedger(path),
                clock=lambda: now,
            )
            queued = service.run(
                "/workflow/daily-panel-enqueue",
                {
                    "_workflow": {"executionId": "n8n-900"},
                    "briefingKind": "midday",
                    "briefingObservedAt": "2026-08-19T11:50:00+09:00",
                    "rule": {"exitCode": 0, "cycle": {"summary": {"fills": 1}}},
                    "hermes": {
                        "exitCode": 0,
                        "cycle": {"summary": {"fills": 0}},
                    },
                },
            )
            claimed = service.run("/workflow/daily-panel-claim", {})
            self.assertEqual(claimed["panelId"], queued["panelId"])
            self.assertEqual(claimed["context"]["briefing"]["kind"], "midday")
            self.assertFalse(claimed["context"]["briefing"]["isFinal"])
            self.assertEqual(
                claimed["context"]["briefing"]["observedAt"],
                "2026-08-19T11:50:00+09:00",
            )

            stages = (
                "independent:gpt",
                "independent:grok",
                "independent:gemini",
                "review:gpt",
                "review:grok",
                "review:gemini",
                "judge:hermes",
            )
            opinions = [
                {
                    "stage": stage,
                    "role": "final judge" if stage == "judge:hermes" else "analyst",
                    "provider": "hermes" if stage == "judge:hermes" else "cursor-agent",
                    "model": "hermes-default" if stage == "judge:hermes" else "model",
                    "content": "최종 판정" if stage == "judge:hermes" else stage,
                    "startedAt": now.isoformat(),
                    "finishedAt": now.isoformat(),
                    "promptTokens": 10,
                    "completionTokens": 2,
                    "totalTokens": 12,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                }
                for stage in stages
            ]
            for opinion in opinions:
                service.run(
                    "/workflow/daily-panel-opinion",
                    {"panelId": queued["panelId"], "opinion": opinion},
                )
            completed = service.run(
                "/workflow/daily-panel-complete",
                {"panelId": queued["panelId"], "opinions": opinions},
            )

            ledger = PaperLedger(path)
            try:
                rows = ledger._connection.execute(
                    "SELECT stage, total_tokens FROM daily_analysis_opinions "
                    "WHERE panel_id = ? ORDER BY stage",
                    (queued["panelId"],),
                ).fetchall()
            finally:
                ledger.close()
        self.assertTrue(completed["reported"]["accepted"])
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(row[1] == 12 for row in rows))
        self.assertEqual(reports[-1]["analysis"], "최종 판정")

    def test_daily_panel_llm_proxies_anthropic_and_gemini_without_duplicate_audit(
        self,
    ) -> None:
        audited: list[object] = []
        gemini_init: list[dict] = []
        service = WorkflowTaskService(
            paper=None,  # type: ignore[arg-type]
            market_scan=None,  # type: ignore[arg-type]
            market_analyzer=None,  # type: ignore[arg-type]
            daily_analyzer=None,  # type: ignore[arg-type]
            market_reporter=None,  # type: ignore[arg-type]
            paper_reporter=None,  # type: ignore[arg-type]
            daily_reporter=None,  # type: ignore[arg-type]
            failure_reporter=None,  # type: ignore[arg-type]
            audit=lambda log: (audited.append(log), "run-1")[1],
        )
        from toss_trader.llm import LlmResult

        fake_anthropic = LlmResult(
            content="최종 판정 OK",
            provider="anthropic",
            model="claude-opus-5-5",
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
        )
        fake_gemini = LlmResult(
            content="거시 판단 OK",
            provider="gemini",
            model="gemini-3.8-flash",
            prompt_tokens=80,
            completion_tokens=15,
            total_tokens=95,
        )
        with (
            patch.dict(
                "os.environ",
                {
                    "ANTHROPIC_API_KEY": "sk-ant-test-key-1234567890",
                    "GEMINI_API_KEY": "AIza-test-gemini-key-1234567890",
                },
                clear=False,
            ),
            patch(
                "toss_trader.llm.AnthropicAnalyzer.complete",
                return_value=fake_anthropic,
            ),
            patch(
                "toss_trader.llm.GeminiAnalyzer.complete",
                return_value=fake_gemini,
            ),
            patch(
                "toss_trader.llm.GeminiAnalyzer.__init__",
                side_effect=lambda **kwargs: gemini_init.append(kwargs),
            ),
        ):
            anth = service.run(
                "/workflow/daily-panel-llm",
                {
                    "provider": "anthropic",
                    "model": "claude-opus-5-5",
                    "role": "final judge",
                    "prompt": "judge prompt",
                    "maxTokens": 3072,
                },
            )
            gem = service.run(
                "/workflow/daily-panel-llm",
                {
                    "provider": "gemini",
                    "model": "gemini-3.8-flash",
                    "role": "Risk Manager",
                    "prompt": "macro prompt",
                    "maxTokens": 2048,
                },
            )

        self.assertEqual(anth["provider"], "anthropic")
        self.assertEqual(anth["model"], "claude-opus-5-5")
        self.assertEqual(anth["content"], "최종 판정 OK")
        self.assertEqual(anth["totalTokens"], 120)
        self.assertEqual(gem["provider"], "gemini")
        self.assertEqual(gem["model"], "gemini-3.8-flash")
        self.assertEqual(gem["content"], "거시 판단 OK")
        self.assertEqual(gem["totalTokens"], 95)
        self.assertEqual(audited, [])
        self.assertEqual(
            [kwargs["thinking_level"] for kwargs in gemini_init], ["low"]
        )

    def test_market_session_uses_toss_calendar_for_schedule_gate(self) -> None:
        checked_at: list[datetime] = []
        now = datetime(2026, 8, 15, 0, 0, tzinfo=UTC)

        def market_session(value: datetime) -> MarketSession:
            checked_at.append(value)
            return MarketSession(
                country="KR",
                business_date=value.date(),
                is_business_day=False,
                market_open_at=None,
                market_close_at=None,
            )

        service = WorkflowTaskService(
            paper=None,  # type: ignore[arg-type]
            market_scan=None,  # type: ignore[arg-type]
            market_analyzer=None,  # type: ignore[arg-type]
            daily_analyzer=None,  # type: ignore[arg-type]
            market_reporter=None,  # type: ignore[arg-type]
            paper_reporter=None,  # type: ignore[arg-type]
            daily_reporter=None,  # type: ignore[arg-type]
            failure_reporter=None,  # type: ignore[arg-type]
            market_session=market_session,
            clock=lambda: now,
        )

        result = service.run("/workflow/market-session", {})

        self.assertEqual(checked_at, [now])
        self.assertEqual(
            result,
            {
                "ok": True,
                "country": "KR",
                "businessDate": "2026-08-15",
                "isBusinessDay": False,
                "marketOpenAt": None,
                "marketCloseAt": None,
            },
        )

    def test_completes_direct_market_hermes_response_and_audits_tokens(self) -> None:
        audits: list[AutomationRunLog] = []

        class NeverCalledAnalyzer:
            def analyze(self, _: dict[str, object]) -> HermesAnalysis:
                raise AssertionError("Python must not call Hermes")

        class StubReporter:
            def report(self, _: dict[str, object]) -> dict[str, object]:
                return {"accepted": True}

        service = WorkflowTaskService(
            paper=None,  # type: ignore[arg-type]
            market_scan=None,  # type: ignore[arg-type]
            market_analyzer=NeverCalledAnalyzer(),  # type: ignore[arg-type]
            daily_analyzer=NeverCalledAnalyzer(),  # type: ignore[arg-type]
            market_reporter=StubReporter(),  # type: ignore[arg-type]
            paper_reporter=StubReporter(),  # type: ignore[arg-type]
            daily_reporter=StubReporter(),  # type: ignore[arg-type]
            failure_reporter=StubReporter(),  # type: ignore[arg-type]
            audit=lambda run: audits.append(run) or "audit-1",
            clock=lambda: datetime(2026, 8, 13, 0, 0, tzinfo=UTC),
        )
        scan = {
            "exitCode": 0,
            "scan": {"markets": [], "candidates": [], "errors": []},
        }

        result = service.run(
            "/workflow/hermes-market-result",
            {
                "scan": scan,
                "hermesResponse": {
                    "choices": [{"message": {"content": "시장 의견"}}],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 20,
                        "total_tokens": 120,
                    },
                },
            },
        )

        self.assertEqual(result["opinion"], "시장 의견")
        self.assertEqual(result["hermesUsage"]["totalTokens"], 120)
        self.assertEqual(audits[0].run_type, "market_scan")
        self.assertEqual(audits[0].total_tokens, 120)
        self.assertEqual(audits[0].details["assistant"], "시장 의견")
        self.assertEqual(audits[1].run_type, "n8n_flow")
        self.assertEqual(audits[1].stage, "hermes-market-result")
        self.assertEqual(audits[1].total_tokens, 120)

    def test_audits_n8n_stage_context_without_request_payload(self) -> None:
        audits: list[AutomationRunLog] = []

        class StubProcess:
            def run(self) -> dict[str, object]:
                return {
                    "exitCode": 0,
                    "scan": {"markets": [], "candidates": [], "errors": []},
                }

        class StubReporter:
            def report(self, _: dict[str, object]) -> dict[str, object]:
                return {"accepted": True}

        service = WorkflowTaskService(
            paper=None,  # type: ignore[arg-type]
            market_scan=StubProcess(),  # type: ignore[arg-type]
            market_analyzer=None,  # type: ignore[arg-type]
            daily_analyzer=None,  # type: ignore[arg-type]
            market_reporter=StubReporter(),  # type: ignore[arg-type]
            paper_reporter=StubReporter(),  # type: ignore[arg-type]
            daily_reporter=StubReporter(),  # type: ignore[arg-type]
            failure_reporter=StubReporter(),  # type: ignore[arg-type]
            audit=lambda run: audits.append(run) or "flow-audit-1",
            clock=lambda: datetime(2026, 8, 13, 0, 0, tzinfo=UTC),
        )

        service.run(
            "/workflow/market-scan",
            {
                "_workflow": {
                    "workflowId": "toss-trader-market-scan",
                    "executionId": "321",
                    "trigger": "production",
                    "stage": "market-scan",
                },
                "authorization": "must-not-be-audited",
            },
        )

        self.assertEqual(audits[0].run_type, "n8n_flow")
        self.assertEqual(audits[0].status, "succeeded")
        self.assertEqual(audits[0].details["executionId"], "321")  # type: ignore[index]
        self.assertNotIn("authorization", json.dumps(audits[0].details))

    def test_failure_report_is_compact_and_keeps_error_details_in_audit(self) -> None:
        audits: list[AutomationRunLog] = []
        reports: list[dict[str, object]] = []

        class StubReporter:
            def report(self, value: dict[str, object]) -> dict[str, object]:
                reports.append(value)
                return {"accepted": True}

        service = WorkflowTaskService(
            paper=None,  # type: ignore[arg-type]
            market_scan=None,  # type: ignore[arg-type]
            market_analyzer=None,  # type: ignore[arg-type]
            daily_analyzer=None,  # type: ignore[arg-type]
            market_reporter=StubReporter(),
            paper_reporter=StubReporter(),
            daily_reporter=StubReporter(),
            failure_reporter=StubReporter(),
            audit=lambda run: audits.append(run) or "audit-1",
            clock=lambda: datetime(2026, 8, 13, 0, 0, tzinfo=UTC),
        )

        service.run(
            "/workflow/report-failure",
            {
                "_workflow": {
                    "workflowId": "toss-trader-daily",
                    "executionId": "162",
                    "stage": "rule-cycle",
                    "portfolioId": "rule",
                    "interval": "1d",
                    "status": "failed",
                },
                "response": {
                    "exitCode": 3,
                    "cycle": {
                        "summary": {"symbols": 17, "failed": 1, "fills": 0},
                        "items": [
                            {"symbol": "487400", "error": "daily candles unavailable"}
                        ],
                    },
                },
            },
        )

        message = str(reports[0]["analysis"])
        self.assertIn("workflow: toss-trader-daily / execution: 162", message)
        self.assertIn("단계: rule-cycle (rule · 1d)", message)
        self.assertIn("종목 처리 실패: 1/17", message)
        self.assertIn("487400 오류: daily candles unavailable", message)
        self.assertNotIn('"sharedSnapshot"', message)
        self.assertEqual(reports[0]["severity"], "warning")
        self.assertEqual(audits[0].details["failure"]["errors"][0]["symbol"], "487400")  # type: ignore[index]

    def test_rejects_direct_hermes_response_without_content(self) -> None:
        class Stub:
            def report(self, _: dict[str, object]) -> dict[str, object]:
                return {}

        service = WorkflowTaskService(
            paper=None,  # type: ignore[arg-type]
            market_scan=None,  # type: ignore[arg-type]
            market_analyzer=None,  # type: ignore[arg-type]
            daily_analyzer=None,  # type: ignore[arg-type]
            market_reporter=Stub(),  # type: ignore[arg-type]
            paper_reporter=Stub(),  # type: ignore[arg-type]
            daily_reporter=Stub(),  # type: ignore[arg-type]
            failure_reporter=Stub(),  # type: ignore[arg-type]
        )

        with self.assertRaisesRegex(RuntimeError, "missing content"):
            service.run(
                "/workflow/hermes-market-result",
                {
                    "scan": {"exitCode": 0, "scan": {}},
                    "hermesResponse": {"choices": []},
                },
            )

    def test_evaluates_risk_manager_workflow_payload(self) -> None:
        class Stub:
            def report(self, _: dict[str, object]) -> dict[str, object]:
                return {}

        service = WorkflowTaskService(
            paper=None,  # type: ignore[arg-type]
            market_scan=None,  # type: ignore[arg-type]
            market_analyzer=None,  # type: ignore[arg-type]
            daily_analyzer=None,  # type: ignore[arg-type]
            market_reporter=Stub(),  # type: ignore[arg-type]
            paper_reporter=Stub(),  # type: ignore[arg-type]
            daily_reporter=Stub(),  # type: ignore[arg-type]
            failure_reporter=Stub(),  # type: ignore[arg-type]
        )

        result = service.run(
            "/workflow/risk-manager-evaluate",
            {
                "kind": "trade",
                "signal": {
                    "signalId": "signal-1",
                    "symbol": "005930",
                    "side": "SELL",
                    "referencePrice": "70000",
                    "quantity": "2",
                    "reason": "MA20 crossed below MA60",
                },
                "context": {
                    "now": "2026-08-13T06:00:00Z",
                    "marketCloseAt": "2026-08-13T06:30:00Z",
                    "marketIsBusinessDay": True,
                    "positionNotional": "70000",
                    "positionQuantity": "1",
                    "availableCash": "900000",
                    "dailyBuyCount": 0,
                    "openPositionCount": 1,
                    "dailyReturnRate": "0",
                    "consecutiveApiErrors": 0,
                    "seenSignalIds": [],
                    "newBuysAllowed": True,
                    "advisorStatus": None,
                    "advisorRationale": None,
                },
            },
        )

        self.assertFalse(result["approved"])
        self.assertEqual(result["violations"], ["insufficient-position"])

    def test_audits_n8n_risk_manager_decision_without_recalculating(self) -> None:
        audits: list[AutomationRunLog] = []

        class Stub:
            def report(self, _: dict[str, object]) -> dict[str, object]:
                return {}

        service = WorkflowTaskService(
            paper=None,  # type: ignore[arg-type]
            market_scan=None,  # type: ignore[arg-type]
            market_analyzer=None,  # type: ignore[arg-type]
            daily_analyzer=None,  # type: ignore[arg-type]
            market_reporter=Stub(),  # type: ignore[arg-type]
            paper_reporter=Stub(),  # type: ignore[arg-type]
            daily_reporter=Stub(),  # type: ignore[arg-type]
            failure_reporter=Stub(),  # type: ignore[arg-type]
            audit=lambda run: audits.append(run) or "risk-audit-1",
        )

        result = service.run(
            "/workflow/risk-manager-audit",
            {
                "kind": "trade",
                "approved": False,
                "violations": ["max-order-notional"],
                "symbol": "005930",
                "_workflow": {
                    "workflowId": "toss-trader-risk-manager",
                    "executionId": "229",
                    "stage": "risk-manager-evaluate",
                },
            },
        )

        self.assertEqual(
            result,
            {"approved": False, "violations": ["max-order-notional"]},
        )
        self.assertEqual(audits[0].details["symbol"], "005930")


class DailyAutomationTest(unittest.TestCase):
    def test_runs_cycle_then_hermes_then_report(self) -> None:
        calls: list[tuple[str, object]] = []
        cycle = {"exitCode": 0, "cycle": {"summary": {"failed": 0}}}

        service = DailyAutomation(
            run_cycle=lambda: calls.append(("cycle", None)) or cycle,
            analyze=lambda value: calls.append(("hermes", value)) or "정상 완료",
            report=lambda value: calls.append(("report", value)) or {"accepted": True},
            clock=lambda: datetime(2026, 8, 12, 6, 40, tzinfo=UTC),
        )

        result = service.run()

        self.assertEqual([name for name, _ in calls], ["cycle", "hermes", "report"])
        self.assertEqual(result["analysis"], "정상 완료")
        self.assertEqual(result["reported"], {"accepted": True})
        self.assertEqual(result["finishedAt"], "2026-08-12T06:40:00+00:00")

    def test_records_success_with_hermes_token_usage(self) -> None:
        audits: list[AutomationRunLog] = []
        service = DailyAutomation(
            run_cycle=lambda: {
                "exitCode": 0,
                "cycle": {"summary": {"symbols": 1, "fills": 0}},
            },
            analyze=lambda _: HermesAnalysis(
                content="정상",
                prompt_tokens=100,
                completion_tokens=20,
                total_tokens=120,
            ),
            report=lambda _: {"accepted": True},
            audit=lambda run: audits.append(run) or "audit-daily-1",
            clock=lambda: datetime(2026, 8, 12, 6, 40, tzinfo=UTC),
        )

        result = service.run()

        self.assertEqual(result["auditRunId"], "audit-daily-1")
        self.assertEqual(result["hermesUsage"]["totalTokens"], 120)
        self.assertEqual(audits[0].status, "succeeded")
        self.assertEqual(audits[0].total_tokens, 120)

    def test_reports_failure_when_hermes_fails(self) -> None:
        reports: list[dict[str, object]] = []
        audits: list[AutomationRunLog] = []

        def fail(_: dict[str, object]) -> str:
            raise RuntimeError("Hermes unavailable")

        service = DailyAutomation(
            run_cycle=lambda: {"exitCode": 0, "cycle": {}},
            analyze=fail,
            report=lambda value: reports.append(value) or {"accepted": True},
            audit=lambda run: audits.append(run) or "audit-failed-1",
        )

        with self.assertRaisesRegex(RuntimeError, "hermes stage failed"):
            service.run()

        self.assertEqual(reports[0]["stage"], "hermes")
        self.assertFalse(reports[0]["ok"])
        self.assertEqual(audits[0].status, "failed")
        self.assertEqual(audits[0].stage, "hermes")

    def test_rejects_concurrent_run(self) -> None:
        service = DailyAutomation(
            run_cycle=dict,
            analyze=lambda _: "ok",
            report=lambda _: {},
        )
        self.assertTrue(service._lock.acquire(blocking=False))
        try:
            with self.assertRaises(AutomationBusy):
                service.run()
        finally:
            service._lock.release()


class IntradayPaperAutomationTest(unittest.TestCase):
    def test_runs_one_minute_cycle_without_hermes_and_skips_normal_notice(self) -> None:
        notices: list[dict[str, object]] = []
        service = IntradayPaperAutomation(
            run_cycle=lambda: {
                "exitCode": 0,
                "cycle": {
                    "interval": "1m",
                    "summary": {"symbols": 1, "signals": 0, "fills": 0, "failed": 0},
                    "items": [{"symbol": "005930"}],
                },
            },
            report_notice=lambda value: notices.append(value) or {"accepted": True},
            clock=lambda: datetime(2026, 8, 13, 0, 5, tzinfo=UTC),
        )

        result = service.run()

        self.assertTrue(result["ok"])
        self.assertEqual(result["cycle"]["cycle"]["interval"], "1m")
        self.assertEqual(result["notices"], [])
        self.assertEqual(notices, [])
        self.assertNotIn("analysis", result)
        self.assertNotIn("hermesUsage", result)

    def test_reports_paper_fill_notice(self) -> None:
        notices: list[dict[str, object]] = []
        service = IntradayPaperAutomation(
            run_cycle=lambda: {
                "exitCode": 0,
                "cycle": {
                    "summary": {"symbols": 1, "signals": 1, "fills": 1, "failed": 0},
                    "items": [
                        {
                            "symbol": "005930",
                            "fill": {
                                "side": "BUY",
                                "quantity": "1000",
                                "price": "71000",
                            },
                        }
                    ],
                },
            },
            report_notice=lambda value: notices.append(value) or {"accepted": True},
        )

        result = service.run()

        self.assertEqual(result["noticeReported"], {"accepted": True})
        self.assertIn(
            "paper 체결: 005930 BUY 1,000 @ 71,000",
            notices[0]["analysis"],
        )

    def test_process_forces_one_minute_interval_and_disables_trading(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"interval":"1m","summary":{}}',
            stderr="",
        )
        with patch("subprocess.run", return_value=completed) as run:
            result = PaperCycleProcess(interval="1m").run()

        command = run.call_args.args[0]
        environment = run.call_args.kwargs["env"]
        self.assertEqual(command[-2:], ["--interval", "1m"])
        self.assertEqual(environment["TRADING_ENABLED"], "false")
        self.assertEqual(result["cycle"]["interval"], "1m")

    def test_legacy_process_gives_hermes_the_collection_pool(self) -> None:
        rule = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=(
                '{"universe":{"symbols":["005930"],'
                '"collectionSymbols":["005930","000660"]},"summary":{}}'
            ),
            stderr="",
        )
        hermes = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"summary":{}}', stderr=""
        )

        with patch("subprocess.run", side_effect=(rule, hermes)) as run:
            PaperCycleProcess(interval="1m").run()

        hermes_command = run.call_args_list[1].args[0]
        symbols_at = hermes_command.index("--symbols")
        self.assertEqual(
            hermes_command[symbols_at + 1 : symbols_at + 3],
            ["005930", "000660"],
        )

    def test_hermes_task_reuses_rule_market_snapshot(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"summary":{}}', stderr=""
        )
        rule = {
            "cycle": {
                "universe": {
                    "runId": "universe-1",
                    "symbols": ["005930", "000660"],
                    "entrySymbols": ["005930"],
                },
                "sharedSnapshot": {
                    "version": 1,
                    "symbols": ["005930", "000660"],
                    "interval": "1m",
                    "evaluatedAt": "2026-08-13T05:00:00+00:00",
                    "collections": [None, None],
                    "signals": [None, None],
                    "errors": [None, None],
                    "apiFailed": False,
                    "newBuysAllowed": True,
                },
                "hermesSnapshot": {
                    "version": 1,
                    "symbols": ["005930", "000660", "035420"],
                    "interval": "1m",
                    "evaluatedAt": "2026-08-13T05:00:00+00:00",
                    "collections": [None, None, None],
                    "signals": [None, None, None],
                    "errors": [None, None, None],
                    "apiFailed": False,
                    "newBuysAllowed": True,
                    "hunterEntry": {
                        "paperOnly": True,
                        "selected": [{"symbol": "035420"}],
                    },
                },
            }
        }

        with patch("subprocess.run", return_value=completed) as run:
            result = PaperPortfolioProcess().run(
                portfolio_id="hermes", interval="1m", rule_cycle=rule
            )

        command = run.call_args.args[0]
        self.assertIn("--hermes-advisor", command)
        self.assertIn("--snapshot-stdin", command)
        self.assertNotIn("--symbols", command)
        submitted = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(submitted["symbols"], ["005930", "000660", "035420"])
        self.assertEqual(submitted["interval"], "1m")
        self.assertTrue(submitted["hunterEntry"]["paperOnly"])
        self.assertEqual(result["exitCode"], 0)


class DailyAutomationNoticeTest(unittest.TestCase):
    def test_reports_noteworthy_cycle_before_hermes(self) -> None:
        calls: list[tuple[str, object]] = []
        cycle = {
            "exitCode": 0,
            "cycle": {
                "summary": {"symbols": 1, "signals": 1, "fills": 1, "failed": 0},
                "items": [
                    {
                        "symbol": "005930",
                        "fill": {
                            "side": "BUY",
                            "quantity": "1",
                            "price": "71000",
                        },
                    }
                ],
            },
        }

        service = DailyAutomation(
            run_cycle=lambda: calls.append(("cycle", None)) or cycle,
            analyze=lambda value: calls.append(("hermes", value)) or "체결 1건",
            report=lambda value: calls.append(("report", value)) or {"accepted": True},
            report_notice=lambda value: (
                calls.append(("notice", value)) or {"accepted": True}
            ),
        )

        result = service.run()

        self.assertEqual(
            [name for name, _ in calls], ["cycle", "notice", "hermes", "report"]
        )
        notice = calls[1][1]
        self.assertEqual(notice["severity"], "info")
        self.assertIn("paper 체결: 005930 BUY 1 @ 71,000", notice["analysis"])
        self.assertEqual(result["noticeReported"], {"accepted": True})

    def test_skips_notice_for_normal_cycle_without_events(self) -> None:
        notices: list[dict[str, object]] = []
        service = DailyAutomation(
            run_cycle=lambda: {
                "exitCode": 0,
                "cycle": {
                    "summary": {
                        "symbols": 1,
                        "signals": 0,
                        "fills": 0,
                        "failed": 0,
                    },
                    "items": [{"symbol": "005930"}],
                },
            },
            analyze=lambda _: "정상",
            report=lambda _: {"accepted": True},
            report_notice=lambda value: notices.append(value) or {"accepted": True},
        )

        result = service.run()

        self.assertEqual(notices, [])
        self.assertEqual(result["notices"], [])
        self.assertNotIn("noticeReported", result)

    def test_notice_failure_does_not_block_daily_analysis_and_report(self) -> None:
        calls: list[str] = []

        def fail_notice(_: dict[str, object]) -> dict[str, object]:
            calls.append("notice")
            raise RuntimeError("Alertmanager notice failed")

        service = DailyAutomation(
            run_cycle=lambda: {
                "exitCode": 0,
                "cycle": {
                    "summary": {
                        "symbols": 1,
                        "signals": 1,
                        "fills": 1,
                        "failed": 0,
                    },
                    "items": [
                        {
                            "symbol": "005930",
                            "fill": {
                                "side": "BUY",
                                "quantity": "1",
                                "price": "71000",
                            },
                        }
                    ],
                },
            },
            analyze=lambda _: calls.append("hermes") or "일일 분석",
            report=lambda _: calls.append("report") or {"accepted": True},
            report_notice=fail_notice,
        )

        result = service.run()

        self.assertEqual(calls, ["notice", "hermes", "report"])
        self.assertEqual(result["analysis"], "일일 분석")
        self.assertEqual(result["reported"], {"accepted": True})
        self.assertEqual(result["noticeReportError"], "Alertmanager notice failed")


class PaperCycleNoticeTest(unittest.TestCase):
    def test_detects_failures_risk_rejection_api_streak_and_loss_limit(self) -> None:
        notice = paper_cycle_notice(
            {
                "exitCode": 3,
                "cycle": {
                    "dailyReturnRate": "-0.031",
                    "consecutiveApiErrors": 5,
                    "summary": {
                        "symbols": 2,
                        "signals": 1,
                        "fills": 0,
                        "failed": 1,
                    },
                    "items": [
                        {"symbol": "005930", "error": "Toss API timeout"},
                        {
                            "symbol": "AAPL",
                            "decision": {
                                "approved": False,
                                "violations": ["daily-loss-limit"],
                            },
                        },
                    ],
                },
            }
        )

        self.assertIsNotNone(notice)
        self.assertEqual(notice.severity, "critical")
        self.assertIn("cycle 종료 코드: 3", notice.lines)
        self.assertIn("종목 처리 실패: 1/2", notice.lines)
        self.assertIn("Toss API 오류 연속: 5회", notice.lines)
        self.assertIn("일일 손실 한도 도달: -3.10%", notice.lines)
        self.assertIn("005930 오류: Toss API timeout", notice.lines)
        self.assertIn("AAPL RiskManager 거부: daily-loss-limit", notice.lines)

    def test_ignores_duplicate_signal_rejection(self) -> None:
        notice = paper_cycle_notice(
            {
                "exitCode": 0,
                "cycle": {
                    "summary": {"symbols": 1, "signals": 1, "fills": 0, "failed": 0},
                    "items": [
                        {
                            "symbol": "005930",
                            "decision": {
                                "approved": False,
                                "violations": ["duplicate-signal"],
                            },
                        }
                    ],
                },
            }
        )

        self.assertIsNone(notice)

    def test_ignores_max_open_positions_rejection(self) -> None:
        notice = paper_cycle_notice(
            {
                "exitCode": 0,
                "cycle": {
                    "summary": {"symbols": 1, "signals": 1, "fills": 0, "failed": 0},
                    "items": [
                        {
                            "symbol": "003010",
                            "decision": {
                                "approved": False,
                                "violations": ["max-open-positions"],
                            },
                        }
                    ],
                },
            }
        )

        self.assertIsNone(notice)

    def test_reports_first_advisor_veto_but_not_its_carry_over(self) -> None:
        def notice_for(violation: str):  # type: ignore[no-untyped-def]
            return paper_cycle_notice(
                {
                    "exitCode": 0,
                    "cycle": {
                        "summary": {
                            "symbols": 1,
                            "signals": 1,
                            "fills": 0,
                            "failed": 0,
                        },
                        "items": [
                            {
                                "symbol": "296640",
                                "decision": {
                                    "approved": False,
                                    "violations": [violation],
                                },
                            }
                        ],
                    },
                }
            )

        first = notice_for("Hermes 거부: 유동성 부족")
        carried = notice_for("Hermes 거부: 이전 거부 유지 — 유동성 부족")

        self.assertIsNotNone(first)
        self.assertEqual(
            first.lines, ("296640 RiskManager 거부: Hermes 거부: 유동성 부족",)
        )
        self.assertIsNone(carried)

    def test_keeps_other_rejections_when_mixed_with_max_open_positions(self) -> None:
        notice = paper_cycle_notice(
            {
                "exitCode": 0,
                "cycle": {
                    "summary": {"symbols": 1, "signals": 1, "fills": 0, "failed": 0},
                    "items": [
                        {
                            "symbol": "003010",
                            "decision": {
                                "approved": False,
                                "violations": [
                                    "max-open-positions",
                                    "max-daily-buys",
                                ],
                            },
                        }
                    ],
                },
            }
        )

        self.assertIsNotNone(notice)
        self.assertEqual(
            notice.lines, ("003010 RiskManager 거부: max-daily-buys",)
        )

    def test_daily_notice_includes_intraday_review(self) -> None:
        notice = paper_cycle_notice(
            {
                "exitCode": 0,
                "cycle": {
                    "summary": {
                        "symbols": 1,
                        "signals": 0,
                        "fills": 0,
                        "failed": 0,
                    },
                    "intradayReview": {
                        "cycles": 3,
                        "symbols": 1,
                        "buyFills": 0,
                        "sellFills": 0,
                        "lastReasons": {"v2-idle": 1},
                        "symbolsDetail": [],
                    },
                },
            }
        )

        assert notice is not None
        self.assertTrue(any("당일 1m 사이클 3" in line for line in notice.lines))
        self.assertTrue(any("v2-idle 1" in line for line in notice.lines))

    def test_comparison_payload_copies_intraday_review(self) -> None:
        payload = _comparison_payload(
            {
                "rule": {
                    "exitCode": 0,
                    "cycle": {"intradayReview": {"cycles": 2, "buyFills": 1}},
                },
                "hermes": {
                    "exitCode": 0,
                    "cycle": {"intradayReview": {"cycles": 2, "buyFills": 0}},
                },
            }
        )

        self.assertEqual(
            payload["cycle"]["middaySnapshotV2"]["portfolios"]["rule"][
                "intradayReview"
            ]["cycles"],
            2,
        )
        self.assertEqual(
            payload["cycle"]["middaySnapshotV2"]["portfolios"]["hermes"][
                "intradayReview"
            ]["buyFills"],
            0,
        )
        self.assertEqual(payload["briefing"]["kind"], "close")
        self.assertTrue(payload["briefing"]["isFinal"])
        self.assertEqual(
            payload["cycle"]["middaySnapshotV2"]["schemaVersion"], 2
        )

    def test_compact_review_preserves_expired_event_shadow(self) -> None:
        compact = _compact_intraday_review(
            {
                "symbolsDetail": [
                    {
                        "symbol": "028260",
                        "transitionCount": 0,
                        "eventGateShadow": {
                            "status": "expired-unresolved",
                            "authoritativeBlocked": True,
                            "shadowOnly": True,
                        },
                        "eventGateAt": "2026-08-26T09:05:00+09:00",
                    }
                ]
            }
        )

        assert compact is not None
        detail = compact["symbolsDetail"][0]
        self.assertEqual(
            detail["eventGateShadow"]["status"], "expired-unresolved"
        )
        self.assertEqual(detail["eventGateAt"], "2026-08-26T09:05:00+09:00")

    def test_comparison_payload_preserves_authoritative_session_accounting(
        self,
    ) -> None:
        accounting = {
            "schemaVersion": 1,
            "scope": "seoul-market-session-to-observed-at",
            "currentCycleFills": 0,
            "sessionBuyFills": 1,
            "sessionSellFills": 0,
            "sessionFills": [
                {
                    "symbol": "005930",
                    "side": "BUY",
                    "quantity": "1",
                    "price": "70000",
                    "executedAt": "2026-08-26T09:10:00+09:00",
                }
            ],
        }
        payload = _comparison_payload(
            {
                "briefingKind": "midday",
                "briefingObservedAt": "2026-08-26T11:50:00+09:00",
                "rule": {
                    "exitCode": 0,
                    "cycle": {"sessionAccountingV1": accounting},
                },
                "hermes": {
                    "exitCode": 0,
                    "cycle": {"sessionAccountingV1": accounting},
                },
            }
        )

        portfolios = payload["cycle"]["middaySnapshotV2"]["portfolios"]
        self.assertEqual(portfolios["rule"]["sessionAccountingV1"], accounting)
        self.assertEqual(portfolios["hermes"]["sessionAccountingV1"], accounting)

    def test_comparison_payload_lifts_stored_market_context(self) -> None:
        payload = _comparison_payload(
            {
                "briefingKind": "midday",
                "briefingObservedAt": "2026-08-24T11:50:00+09:00",
                "rule": {
                    "exitCode": 0,
                    "cycle": {
                        "summary": {},
                        "marketContext": {
                            "status": "ok",
                            "benchmarks": [{"symbol": "069500", "vsOpen": "0.0100"}],
                        },
                    },
                },
                "hermes": {"exitCode": 0, "cycle": {"summary": {}}},
            }
        )

        self.assertEqual(
            payload["cycle"]["middaySnapshotV2"]["marketContext"]["benchmarks"][0][
                "symbol"
            ],
            "069500",
        )
        self.assertNotIn(
            "marketContext",
            payload["cycle"]["middaySnapshotV2"]["portfolios"]["rule"],
        )

    def test_comparison_payload_explains_universe_cache_hit(self) -> None:
        payload = _comparison_payload(
            {
                "briefingKind": "midday",
                "briefingObservedAt": "2026-08-24T11:50:00+09:00",
                "rule": {
                    "exitCode": 0,
                    "cycle": {
                        "summary": {},
                        "universe": {"runId": None, "refreshed": False, "symbols": []},
                    },
                },
                "hermes": {"exitCode": 0, "cycle": {"summary": {}}},
            }
        )
        universe = payload["cycle"]["middaySnapshotV2"]["portfolios"]["rule"]["universe"]
        self.assertTrue(universe["cacheHit"])
        self.assertIn("same-day freeze", universe["cacheMeaning"])

    def test_comparison_payload_rejects_close_kind_at_midday(self) -> None:
        with self.assertRaisesRegex(ValueError, "midday briefingKind"):
            _comparison_payload(
                {
                    "briefingKind": "close",
                    "briefingObservedAt": "2026-08-21T11:50:00+09:00",
                    "rule": {"exitCode": 0, "cycle": {}},
                    "hermes": {"exitCode": 0, "cycle": {}},
                }
            )

    def test_comparison_payload_rejects_midday_kind_at_close(self) -> None:
        with self.assertRaisesRegex(ValueError, "midday briefingKind"):
            _comparison_payload(
                {
                    "briefingKind": "midday",
                    "briefingObservedAt": "2026-08-21T15:40:00+09:00",
                    "rule": {"exitCode": 0, "cycle": {}},
                    "hermes": {"exitCode": 0, "cycle": {}},
                }
            )

    def test_comparison_payload_drops_large_raw_cycle_fields(self) -> None:
        payload = _comparison_payload(
            {
                "briefingKind": "midday",
                "briefingObservedAt": "2026-08-21T11:50:00+09:00",
                "rule": {
                    "exitCode": 0,
                    "cycle": {"items": [{"raw": "x" * 20000}], "summary": {}},
                },
                "hermes": {"exitCode": 0, "cycle": {"summary": {}}},
            }
        )

        self.assertNotIn(
            "items",
            payload["cycle"]["middaySnapshotV2"]["portfolios"]["rule"],
        )
        self.assertLess(len(json.dumps(payload)), 12000)

    def test_comparison_payload_bounds_full_thirty_symbol_reviews(self) -> None:
        details = [
            {
                "symbol": f"{index:06d}",
                "firstReason": "setup-v2:waiting:first-session-bar",
                "lastReason": "setup-v2:violation:missing-price-setup",
                "firstObservedAt": "2026-08-21T09:00:00+09:00",
                "lastObservedAt": "2026-08-21T11:45:00+09:00",
                "transitionCount": index,
                "reasonClass": "normal-rejection",
                "reasonCounts": {f"reason-{value}": value for value in range(10)},
                "buyFills": 0,
                "sellFills": 0,
            }
            for index in range(30)
        ]
        review = {
            "schemaVersion": 2,
            "cycles": 35,
            "symbols": 30,
            "buyFills": 0,
            "sellFills": 0,
            "lastReasons": {"setup-v2:violation:missing-price-setup": 30},
            "reasonClasses": {"normal-rejection": 30},
            "changedFacts": details,
            "symbolsDetail": details,
        }

        payload = _comparison_payload(
            {
                "briefingKind": "midday",
                "briefingObservedAt": "2026-08-21T11:50:00+09:00",
                "rule": {"exitCode": 0, "cycle": {"intradayReview": review}},
                "hermes": {"exitCode": 0, "cycle": {"intradayReview": review}},
            }
        )

        self.assertEqual(
            len(
                payload["cycle"]["middaySnapshotV2"]["portfolios"]["rule"][
                    "intradayReview"
                ]["changedFacts"]
            ),
            30,
        )
        self.assertEqual(
            len(
                payload["cycle"]["middaySnapshotV2"]["portfolios"]["hermes"][
                    "intradayReview"
                ]["changedFacts"]
            ),
            30,
        )
        self.assertLessEqual(len(json.dumps(payload)), 12000)

    def test_comparison_payload_rejects_unknown_briefing_kind(self) -> None:
        with self.assertRaisesRegex(ValueError, "briefingKind"):
            _comparison_payload(
                {
                    "briefingKind": "opening",
                    "rule": {"exitCode": 0},
                    "hermes": {"exitCode": 0},
                }
            )


class MarketScanAutomationTest(unittest.TestCase):
    def test_beginner_prompt_distinguishes_missing_data_from_rejection(self) -> None:
        self.assertIn("주식 초보", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("전문용어는 바로 쉬운 말", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("'missing:*'", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("가격 데이터가 있지만", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("PIT 수급 6세션은 필수", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("v2.3에서 가점 신호", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("시스템 장애인지, 데이터 부족인지, 조건 미통과인지", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("ruleApproved", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("hermesExperimental", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("discovery-symbols", MARKET_SCAN_SYSTEM_PROMPT)
        self.assertIn("10:01~10:05", MARKET_SCAN_SYSTEM_PROMPT)

    def test_sends_only_market_scan_json_to_hermes(self) -> None:
        analyzed: list[dict[str, object]] = []
        scan = {
            "markets": [{"symbol": "069500", "regime": "NEUTRAL"}],
            "candidates": [{"symbol": "068270", "score": "18.0851"}],
            "errors": {},
        }
        service = MarketScanAutomation(
            run_scan=lambda: {"exitCode": 0, "scan": scan},
            analyze=lambda value: analyzed.append(value) or "LLM 시장 의견입니다.",
            report=lambda _: {"accepted": True},
        )

        result = service.run()

        self.assertTrue(result["ok"])
        self.assertEqual(analyzed, [scan])

    def test_reports_hermes_failure_without_fallback_opinion(self) -> None:
        reports: list[dict[str, object]] = []

        def fail(_: dict[str, object]) -> str:
            raise RuntimeError("Hermes API request failed")

        service = MarketScanAutomation(
            run_scan=lambda: {
                "exitCode": 0,
                "scan": {"markets": [], "candidates": [], "errors": {}},
            },
            analyze=fail,
            report=lambda value: reports.append(value) or {"accepted": True},
        )

        with self.assertRaisesRegex(RuntimeError, "hermes stage failed"):
            service.run()

        self.assertEqual(reports[0]["stage"], "hermes")
        self.assertNotIn("opinion", reports[0])
        self.assertNotIn("analysis", reports[0])


class HermesAnalyzerTest(unittest.TestCase):
    def test_posts_bearer_authenticated_json_without_tools(self) -> None:
        class Response:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(
                    {
                        "choices": [{"message": {"content": "시장 의견입니다."}}],
                        "usage": {
                            "prompt_tokens": 436,
                            "completion_tokens": 6,
                            "total_tokens": 442,
                        },
                    }
                ).encode()

        scan = {"markets": [], "candidates": [], "errors": {}}
        analyzer = HermesAnalyzer(
            api_key="a" * 32,
            base_url="http://hermes-analysis:8642",
            system_prompt="시장 분석",
        )

        with patch("urllib.request.urlopen", return_value=Response()) as urlopen:
            result = analyzer.analyze(scan)

        request = urlopen.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(result.content, "시장 의견입니다.")
        self.assertEqual(result.prompt_tokens, 436)
        self.assertEqual(result.completion_tokens, 6)
        self.assertEqual(result.total_tokens, 442)
        self.assertEqual(request.get_header("Authorization"), f"Bearer {'a' * 32}")
        self.assertEqual(json.loads(body["messages"][1]["content"]), scan)
        self.assertNotIn("tools", body)


class AlertmanagerReporterTest(unittest.TestCase):
    def test_hermes_failure_message_is_explicit(self) -> None:
        captured: list[list[dict[str, object]]] = []

        class Response:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self) -> bytes:
                return b""

        def send(request: object, **_: object) -> Response:
            captured.append(json.loads(request.data))
            return Response()

        reporter = AlertmanagerReporter(alert_name="TossTraderMarketScan")
        with patch("urllib.request.urlopen", side_effect=send):
            reporter.report(
                {
                    "ok": False,
                    "stage": "hermes",
                    "error": "Hermes API request failed",
                }
            )

        description = captured[0][0]["annotations"]["description"]
        self.assertIn("Hermes 분석 실패", description)
        self.assertIn("Hermes API request failed", description)

    def test_cycle_failure_preserves_generated_analysis(self) -> None:
        transport: list[dict[str, object]] = []

        class Response:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self) -> bytes:
                return b""

        def open_request(request, timeout):
            del timeout
            transport.extend(json.loads(request.data))
            return Response()

        reporter = AlertmanagerReporter(url="http://alertmanager")
        with patch("urllib.request.urlopen", side_effect=open_request):
            reporter.report(
                {
                    "ok": False,
                    "analysis": "종목 처리 실패: 15/15\n487400 오류: 일봉 부족",
                }
            )

        description = transport[0]["annotations"]["description"]
        self.assertIn("종목 처리 실패: 15/15", description)
        self.assertIn("487400 오류: 일봉 부족", description)
        self.assertNotIn("unknown: failed", description)

    def test_uses_explicit_notice_severity(self) -> None:
        captured: list[list[dict[str, object]]] = []

        class Response:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self) -> bytes:
                return b""

        def send(request: object, **_: object) -> Response:
            captured.append(json.loads(request.data))
            return Response()

        reporter = AlertmanagerReporter(alert_name="TossTraderPaperCycleNotice")
        with patch("urllib.request.urlopen", side_effect=send):
            result = reporter.report(
                {
                    "ok": True,
                    "cycle": {"exitCode": 0},
                    "severity": "critical",
                    "analysis": "일일 손실 한도 도달",
                }
            )

        self.assertEqual(result["severity"], "critical")
        self.assertEqual(captured[0][0]["labels"]["severity"], "critical")


class AutomationHttpTest(unittest.TestCase):
    def test_health_and_daily_run_routes(self) -> None:
        service = DailyAutomation(
            run_cycle=lambda: {"exitCode": 0},
            analyze=lambda _: "ok",
            report=lambda _: {"accepted": True},
        )

        health = automation_response("GET", "/healthz", service)
        run = automation_response("POST", "/run-daily", service)

        self.assertEqual(health, (200, {"status": "ok"}))
        self.assertEqual(run[0], 200)
        self.assertTrue(run[1]["ok"])

    def test_rejects_unknown_or_wrong_method(self) -> None:
        service = DailyAutomation(
            run_cycle=dict,
            analyze=lambda _: "ok",
            report=lambda _: {},
        )

        self.assertEqual(automation_response("GET", "/run-daily", service)[0], 405)
        self.assertEqual(automation_response("POST", "/unknown", service)[0], 404)

    def test_serializes_response_without_secrets(self) -> None:
        service = DailyAutomation(
            run_cycle=lambda: {"exitCode": 0},
            analyze=lambda _: "ok",
            report=lambda _: {"accepted": True},
        )

        _, payload = automation_response("POST", "/run-daily", service)

        encoded = json.dumps(payload)
        self.assertNotIn("API_KEY", encoded)
        self.assertNotIn("TOKEN", encoded)

    def test_market_scan_route_uses_llm_opinion(self) -> None:
        daily = DailyAutomation(
            run_cycle=dict, analyze=lambda _: "ok", report=lambda _: {}
        )
        calls: list[dict[str, object]] = []
        analyzed: list[dict[str, object]] = []
        market = MarketScanAutomation(
            run_scan=lambda: {"exitCode": 0, "scan": {"markets": [], "candidates": []}},
            analyze=lambda value: analyzed.append(value) or "LLM 시장 의견",
            report=lambda value: calls.append(value) or {"accepted": True},
        )

        status, payload = automation_response(
            "POST", "/run-market-scan", daily, market_service=market
        )

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["opinion"], "LLM 시장 의견")
        self.assertEqual(payload["reported"], {"accepted": True})
        self.assertEqual(analyzed, [{"markets": [], "candidates": []}])
        self.assertEqual(len(calls), 1)

    def test_intraday_route_runs_paper_only_service(self) -> None:
        daily = DailyAutomation(
            run_cycle=dict, analyze=lambda _: "ok", report=lambda _: {}
        )
        intraday = IntradayPaperAutomation(
            run_cycle=lambda: {
                "exitCode": 0,
                "cycle": {"interval": "1m", "summary": {}},
            },
            report_notice=lambda _: {"accepted": True},
        )

        status, payload = automation_response(
            "POST", "/run-paper-cycle", daily, intraday_service=intraday
        )

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["cycle"]["cycle"]["interval"], "1m")

    def test_routes_n8n_workflow_task_with_json_payload(self) -> None:
        daily = DailyAutomation(
            run_cycle=dict, analyze=lambda _: "ok", report=lambda _: {}
        )
        calls: list[tuple[str, dict[str, object]]] = []

        class WorkflowStub:
            def run(self, path: str, payload: dict[str, object]) -> dict[str, object]:
                calls.append((path, payload))
                return {"exitCode": 0, "cycle": {"portfolioId": "hermes"}}

        status, payload = automation_response(
            "POST",
            "/workflow/paper-hermes-1m",
            daily,
            workflow_service=WorkflowStub(),  # type: ignore[arg-type]
            payload={"rule": {"exitCode": 0}},
        )

        self.assertEqual(status, 200)
        self.assertEqual(payload["cycle"]["portfolioId"], "hermes")
        self.assertEqual(
            calls,
            [("/workflow/paper-hermes-1m", {"rule": {"exitCode": 0}})],
        )


if __name__ == "__main__":
    unittest.main()
