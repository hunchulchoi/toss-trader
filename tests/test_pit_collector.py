from __future__ import annotations

import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

from toss_trader.pit_collector import (
    PitCollectionResult,
    PitCollectionStageError,
    future_kr_sessions,
    run_pit_collection,
    seconds_until_next_run,
    serve_pit_collector,
)

SEOUL = ZoneInfo("Asia/Seoul")


class FakeCalendar:
    def __init__(self, open_days: set[date]) -> None:
        self.open_days = open_days

    def regular_session(self, country: str, *, now: datetime):
        return type(
            "Session",
            (),
            {"is_business_day": now.date() in self.open_days},
        )()


class FakeCollector:
    def __init__(self) -> None:
        self.universe_call = None
        self.event_call = None

    def collect_universe(self, *, start: date, end: date) -> int:
        self.universe_call = (start, end)
        return 42

    def collect_events(
        self,
        *,
        start: date,
        end: date,
        additional_sessions=(),
        checkpoint_through=None,
    ) -> int:
        self.event_call = (
            start,
            end,
            tuple(additional_sessions),
            checkpoint_through,
        )
        return 7


class FakeFlowCollector:
    def __init__(self) -> None:
        self.call = None

    def collect(self, **kwargs) -> int:
        self.call = kwargs
        return 12


class FailedFlowCollector(FakeFlowCollector):
    @property
    def failures(self) -> tuple[str, ...]:
        return ("KIS token request failed: EGW00133",)


class PitCollectorTest(unittest.TestCase):
    def test_future_sessions_skip_weekend_and_holiday(self) -> None:
        open_days = {
            date(2026, 8, 19),
            date(2026, 8, 21),
            date(2026, 8, 24),
        }
        pauses: list[float] = []

        result = future_kr_sessions(
            FakeCalendar(open_days),
            start=date(2026, 8, 19),
            request_pause=pauses.append,
        )

        self.assertEqual(result, tuple(sorted(open_days)))
        self.assertTrue(pauses)

    def test_collection_uses_recent_window_and_future_sessions(self) -> None:
        collector = FakeCollector()
        open_days = {
            date(2026, 8, 18),
            date(2026, 8, 19),
            date(2026, 8, 20),
            date(2026, 8, 21),
        }

        result = run_pit_collection(
            collector,
            FakeCalendar(open_days),
            now=datetime(2026, 8, 18, 18, 30, tzinfo=SEOUL),
        )

        self.assertEqual(collector.universe_call, (date(2026, 8, 4), date(2026, 8, 18)))
        self.assertEqual(
            collector.event_call,
            (
                date(2026, 8, 4),
                date(2026, 8, 18),
                tuple(sorted(open_days)),
                date(2026, 8, 17),
            ),
        )
        self.assertEqual(result.universe_rows, 42)
        self.assertEqual(result.event_rows, 7)
        self.assertEqual(result.flow_status, "UNKNOWN_NO_AUTHORIZED_SOURCE")

    def test_next_run_includes_after_midnight_event_finalization(self) -> None:
        before = datetime(2026, 8, 18, 18, 0, tzinfo=SEOUL)
        after = datetime(2026, 8, 18, 19, 0, tzinfo=SEOUL)
        after_midnight = datetime(2026, 8, 19, 0, 11, tzinfo=SEOUL)

        self.assertEqual(seconds_until_next_run(before), 30 * 60)
        self.assertEqual(seconds_until_next_run(after), 5 * 60 * 60 + 10 * 60)
        self.assertEqual(
            seconds_until_next_run(after_midnight),
            18 * 60 * 60 + 19 * 60,
        )

    def test_kis_flow_waits_until_provider_window(self) -> None:
        flow = FakeFlowCollector()
        result = run_pit_collection(
            FakeCollector(),
            FakeCalendar(
                {
                    date(2026, 8, 18),
                    date(2026, 8, 19),
                    date(2026, 8, 20),
                    date(2026, 8, 21),
                }
            ),
            now=datetime(2026, 8, 18, 11, 45, tzinfo=SEOUL),
            flow_collector=flow,
            flow_symbols=["005930"],
        )

        self.assertIsNone(flow.call)
        self.assertEqual(result.flow_status, "WAITING_FOR_KIS_1540")

    def test_kis_flow_collects_completed_day_after_provider_window(self) -> None:
        flow = FakeFlowCollector()
        result = run_pit_collection(
            FakeCollector(),
            FakeCalendar(
                {
                    date(2026, 8, 18),
                    date(2026, 8, 19),
                    date(2026, 8, 20),
                    date(2026, 8, 21),
                }
            ),
            now=datetime(2026, 8, 18, 18, 30, tzinfo=SEOUL),
            flow_collector=flow,
            flow_symbols=["005930"],
        )

        self.assertEqual(flow.call["completed_through"], date(2026, 8, 18))
        self.assertEqual(result.flow_rows, 12)
        self.assertEqual(result.flow_status, "AVAILABLE_FIRST_OBSERVED")

    def test_kis_flow_skips_closed_market_days(self) -> None:
        flow = FakeFlowCollector()
        result = run_pit_collection(
            FakeCollector(),
            FakeCalendar(
                {
                    date(2026, 8, 14),
                    date(2026, 8, 17),
                    date(2026, 8, 18),
                    date(2026, 8, 19),
                    date(2026, 8, 20),
                }
            ),
            now=datetime(2026, 8, 15, 18, 30, tzinfo=SEOUL),
            flow_collector=flow,
            flow_symbols=["005930"],
        )

        self.assertIsNone(flow.call)
        self.assertEqual(result.flow_rows, 0)
        self.assertEqual(result.flow_status, "SKIPPED_MARKET_CLOSED")
        self.assertEqual(result.flow_failures, ())

    def test_kis_flow_failure_is_exposed_for_alerting(self) -> None:
        flow = FailedFlowCollector()
        result = run_pit_collection(
            FakeCollector(),
            FakeCalendar(
                {
                    date(2026, 8, 18),
                    date(2026, 8, 19),
                    date(2026, 8, 20),
                    date(2026, 8, 21),
                }
            ),
            now=datetime(2026, 8, 18, 18, 30, tzinfo=SEOUL),
            flow_collector=flow,
            flow_symbols=["005930"],
        )

        self.assertEqual(result.flow_status, "PARTIAL_FAILURE")
        self.assertEqual(result.flow_failures, ("KIS token request failed: EGW00133",))

    def test_daemon_reports_kis_flow_failure_once(self) -> None:
        result = PitCollectionResult(
            started_at="2026-08-18T09:30:00+00:00",
            universe_rows=1,
            event_rows=1,
            future_sessions=(),
            flow_failures=("KIS token request failed: EGW00133",),
        )
        reports: list[PitCollectionResult] = []

        serve_pit_collector(lambda _: result, once=True, report_failure=reports.append)

        self.assertEqual(reports, [result])

    def test_universe_failure_still_collects_events_and_flow(self) -> None:
        class BrokenUniverseCollector(FakeCollector):
            def collect_universe(self, *, start: date, end: date) -> int:
                raise RuntimeError("official API HTTP 400")

        collector = BrokenUniverseCollector()
        flow = FakeFlowCollector()
        open_days = {
            date(2026, 8, 18),
            date(2026, 8, 19),
            date(2026, 8, 20),
            date(2026, 8, 21),
        }

        with self.assertRaises(PitCollectionStageError) as raised:
            run_pit_collection(
                collector,
                FakeCalendar(open_days),
                now=datetime(2026, 8, 18, 18, 30, tzinfo=SEOUL),
                flow_collector=flow,
                flow_symbols=["005930"],
            )

        error = raised.exception
        self.assertEqual(error.stage_errors, {"universe": "official API HTTP 400"})
        self.assertIsNotNone(collector.event_call)
        self.assertIsNotNone(flow.call)
        self.assertEqual(error.result.universe_rows, 0)
        self.assertEqual(error.result.event_rows, 7)
        self.assertEqual(error.result.flow_rows, 12)
        self.assertEqual(error.result.flow_status, "AVAILABLE_FIRST_OBSERVED")
        self.assertIn("universe: official API HTTP 400", str(error))
        self.assertIn("completed: events, flow", str(error))

    def test_event_and_flow_failures_are_reported_together(self) -> None:
        class BrokenEventCollector(FakeCollector):
            def collect_events(self, **kwargs) -> int:
                raise OSError("OpenDART reset")

        class BrokenFlowCollector(FakeFlowCollector):
            def collect(self, **kwargs) -> int:
                raise RuntimeError("KIS gateway timeout")

        collector = BrokenEventCollector()

        with self.assertRaises(PitCollectionStageError) as raised:
            run_pit_collection(
                collector,
                FakeCalendar({date(2026, 8, 18 + offset) for offset in range(4)}),
                now=datetime(2026, 8, 18, 18, 30, tzinfo=SEOUL),
                flow_collector=BrokenFlowCollector(),
                flow_symbols=["005930"],
            )

        error = raised.exception
        self.assertEqual(
            error.stage_errors,
            {"events": "OpenDART reset", "flow": "KIS gateway timeout"},
        )
        self.assertEqual(error.result.universe_rows, 42)
        self.assertEqual(error.result.flow_status, "FAILED")

    def test_serve_reports_partial_flow_failures_from_stage_error(self) -> None:
        partial = PitCollectionResult(
            started_at="2026-08-18T09:30:00+00:00",
            universe_rows=0,
            event_rows=7,
            future_sessions=(),
            flow_rows=3,
            flow_status="PARTIAL_FAILURE",
            flow_failures=("KIS token request failed: EGW00133",),
        )

        def _stage_failure(_: datetime) -> PitCollectionResult:
            raise PitCollectionStageError(
                {"universe": "official API HTTP 400"}, partial
            )

        flow_reports: list[PitCollectionResult] = []
        exception_reports: list[Exception] = []

        with self.assertRaises(PitCollectionStageError):
            serve_pit_collector(
                _stage_failure,
                once=True,
                report_failure=flow_reports.append,
                report_exception=exception_reports.append,
            )

        self.assertEqual(flow_reports, [partial])
        self.assertEqual(len(exception_reports), 1)

    def test_serve_pit_collector_once_raises_on_exception(self) -> None:
        def _failing_run(_: datetime) -> PitCollectionResult:
            raise RuntimeError("official API network failure")

        exception_reports: list[Exception] = []

        with self.assertRaises(RuntimeError):
            serve_pit_collector(
                _failing_run,
                once=True,
                report_exception=exception_reports.append,
            )

        self.assertEqual(len(exception_reports), 1)
        self.assertIn("official API network failure", str(exception_reports[0]))

    def test_serve_pit_collector_daemon_retries_with_backoff_on_transient_error(
        self,
    ) -> None:
        calls = 0
        success_result = PitCollectionResult(
            started_at="2026-08-18T09:30:00+00:00",
            universe_rows=10,
            event_rows=2,
            future_sessions=(),
        )
        sleeps: list[float] = []
        exception_reports: list[Exception] = []

        def _run_with_retry(_: datetime) -> PitCollectionResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("official API HTTP 504")
            return success_result

        def _custom_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise StopIteration

        with self.assertRaises(StopIteration):
            serve_pit_collector(
                _run_with_retry,
                once=False,
                report_exception=exception_reports.append,
                error_retry_delay=120.0,
                sleep_fn=_custom_sleep,
            )

        self.assertEqual(calls, 2)
        self.assertEqual(len(exception_reports), 1)
        self.assertIn("official API HTTP 504", str(exception_reports[0]))
        self.assertEqual(sleeps[0], 120.0)
        self.assertGreater(sleeps[1], 120.0)

    def test_serve_pit_collector_daemon_ignores_report_exception_runtime_error(
        self,
    ) -> None:
        calls = 0
        success_result = PitCollectionResult(
            started_at="2026-08-18T09:30:00+00:00",
            universe_rows=10,
            event_rows=2,
            future_sessions=(),
        )
        sleeps: list[float] = []

        def _run_with_retry(_: datetime) -> PitCollectionResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("network unreachable")
            return success_result

        def _failing_reporter(_: Exception) -> None:
            raise RuntimeError("Alertmanager unreachable")

        def _custom_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise StopIteration

        with self.assertRaises(StopIteration):
            serve_pit_collector(
                _run_with_retry,
                once=False,
                report_exception=_failing_reporter,
                error_retry_delay=60.0,
                sleep_fn=_custom_sleep,
            )

        self.assertEqual(calls, 2)
        self.assertEqual(sleeps[0], 60.0)

    def test_serve_pit_collector_retries_after_10m_and_stops_after_3_failures(
        self,
    ) -> None:
        fixed_now = datetime(2026, 12, 4, 19, 20, tzinfo=SEOUL)
        expected_next_run = seconds_until_next_run(fixed_now)
        calls = 0
        sleeps: list[float] = []
        exception_reports: list[Exception] = []

        def _always_fail(_: datetime) -> PitCollectionResult:
            nonlocal calls
            calls += 1
            raise OSError("timed out")

        def _custom_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                raise StopIteration

        with self.assertRaises(StopIteration):
            serve_pit_collector(
                _always_fail,
                once=False,
                report_exception=exception_reports.append,
                sleep_fn=_custom_sleep,
                now_fn=lambda: fixed_now,
            )

        self.assertEqual(calls, 3)
        self.assertEqual(len(exception_reports), 3)
        self.assertEqual(sleeps, [600.0, 600.0, expected_next_run])

    def test_serve_pit_collector_resets_failures_after_success_or_exhaustion(
        self,
    ) -> None:
        fixed_now = datetime(2026, 12, 4, 19, 20, tzinfo=SEOUL)
        expected_next_run = seconds_until_next_run(fixed_now)
        success_result = PitCollectionResult(
            started_at="2026-12-04T10:20:00+00:00",
            universe_rows=10,
            event_rows=2,
            future_sessions=(),
        )
        calls = 0
        sleeps: list[float] = []

        def _flaky(_: datetime) -> PitCollectionResult:
            nonlocal calls
            calls += 1
            if calls in {1, 2, 4, 5, 6}:
                raise OSError("timed out")
            return success_result

        def _custom_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 6:
                raise StopIteration

        with self.assertRaises(StopIteration):
            serve_pit_collector(
                _flaky,
                once=False,
                sleep_fn=_custom_sleep,
                now_fn=lambda: fixed_now,
            )

        self.assertEqual(calls, 6)
        self.assertEqual(
            sleeps,
            [
                600.0,
                600.0,
                expected_next_run,
                600.0,
                600.0,
                expected_next_run,
            ],
        )

    def test_serve_pit_collector_validates_retry_parameters(self) -> None:
        with self.assertRaises(ValueError):
            serve_pit_collector(lambda _: None, max_error_attempts=0)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            serve_pit_collector(lambda _: None, error_retry_delay=0.0)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
