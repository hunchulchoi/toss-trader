import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Self
from zoneinfo import ZoneInfo

from toss_trader.calendar import MarketSession
from toss_trader.cycle_state import SqliteCycleStateStore
from toss_trader.metrics import (
    MetricsService,
    PostgresMetricsStore,
    SqliteMetricsStore,
    kr_intraday_cycle_expected,
    metrics_response,
)
from toss_trader.models import Side, TradeSignal
from toss_trader.paper import PaperLedger

STARTED = datetime(2026, 8, 12, 6, 0, tzinfo=UTC)
FINISHED = STARTED + timedelta(seconds=2)


def seed_sqlite(database_path: str) -> None:
    archived = PaperLedger(database_path, portfolio_id="legacy")
    archived.execute(
        TradeSignal(
            signal_id="archived-buy",
            symbol="000660",
            side=Side.BUY,
            reference_price=Decimal(900000),
            quantity=Decimal(3),
            reason="archived ledger must not leak into live gauges",
        ),
        executed_at=STARTED,
    )
    archived.close()
    ledger = PaperLedger(database_path, portfolio_id="rule")
    ledger.execute(
        TradeSignal(
            signal_id="metrics-buy",
            symbol="005930",
            side=Side.BUY,
            reference_price=Decimal(70000),
            quantity=Decimal("1.5"),
            reason="metrics fixture",
        ),
        executed_at=STARTED,
    )
    ledger.close()
    state = SqliteCycleStateStore(database_path)
    run_id = state.start_run(started_at=STARTED, interval="1d", symbol_count=2)
    state.finish_run(
        run_id=run_id,
        finished_at=FINISHED,
        status="partial_failure",
        signal_count=1,
        fill_count=0,
        failed_count=1,
        consecutive_api_errors=3,
        daily_return_rate=Decimal("-0.04"),
        error_message="AAPL: timeout",
    )
    state.close()


class SqliteMetricsStoreTest(unittest.TestCase):
    def test_reads_cycle_fill_and_position_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = str(Path(directory) / "paper.db")
            seed_sqlite(database_path)
            store = SqliteMetricsStore(database_path)

            snapshot = store.snapshot(
                generated_at=datetime(2026, 8, 12, 7, 0, tzinfo=UTC)
            )
            store.close()

        assert snapshot.latest_run is not None
        self.assertEqual(snapshot.latest_run.status, "partial_failure")
        self.assertEqual(snapshot.latest_run.daily_return_rate, Decimal("-0.04"))
        self.assertEqual(snapshot.run_counts["partial_failure"], 1)
        self.assertEqual(set(snapshot.paper_portfolios), {"rule"})
        rule = snapshot.paper_portfolios["rule"]
        self.assertEqual(rule.fill_count, 1)
        self.assertEqual(rule.position_quantities, {"005930": Decimal("1.5")})
        self.assertEqual(rule.cash_change, Decimal("-105015.0"))

    def test_renders_prometheus_exposition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = str(Path(directory) / "paper.db")
            seed_sqlite(database_path)
            store = SqliteMetricsStore(database_path)
            service = MetricsService(
                store,
                clock=lambda: datetime(2026, 8, 12, 7, 0, tzinfo=UTC),
            )

            output = service.render()
            store.close()

        self.assertIn("toss_trader_up 1", output)
        self.assertIn(
            'toss_trader_cycle_runs_total{status="partial_failure"} 1', output
        )
        self.assertIn("toss_trader_cycle_runs_running 0", output)
        self.assertNotIn('toss_trader_cycle_runs_total{status="running"}', output)
        self.assertIn("toss_trader_cycle_last_daily_return_ratio -0.04", output)
        self.assertIn("toss_trader_cycle_last_consecutive_api_errors 3", output)
        self.assertIn(
            'toss_trader_paper_position_quantity{portfolio="rule",symbol="005930"} 1.5',
            output,
        )
        self.assertNotIn('symbol="000660"', output)
        self.assertIn('toss_trader_paper_fills_total{portfolio="rule"} 1', output)
        self.assertIn('toss_trader_paper_fills_total{portfolio="hermes"} 0', output)
        self.assertIn("toss_trader_paper_initial_cash_krw 1000000", output)
        self.assertIn(
            'toss_trader_paper_available_cash_krw{portfolio="rule"} 894985.0', output
        )
        self.assertIn(
            'toss_trader_paper_available_cash_krw{portfolio="hermes"} 1000000', output
        )
        self.assertIn(
            'toss_trader_paper_deployed_cash_krw{portfolio="rule"} 105015.0', output
        )
        self.assertIn("toss_trader_kr_calendar_ok 0", output)
        self.assertIn("toss_trader_kr_intraday_cycle_expected 1", output)

    def test_closed_kr_session_does_not_expect_intraday_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = str(Path(directory) / "paper.db")
            seed_sqlite(database_path)
            store = SqliteMetricsStore(database_path)
            now = datetime(2026, 8, 15, 12, 0, tzinfo=ZoneInfo("Asia/Seoul"))
            closed = MarketSession(
                country="KR",
                business_date=now.date(),
                is_business_day=False,
                market_open_at=None,
                market_close_at=None,
            )
            service = MetricsService(
                store,
                clock=lambda: now,
                session_lookup=lambda _: closed,
            )

            output = service.render()
            store.close()

        self.assertIn("toss_trader_kr_calendar_ok 1", output)
        self.assertIn("toss_trader_kr_intraday_cycle_expected 0", output)

    def test_open_kr_session_expects_intraday_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = str(Path(directory) / "paper.db")
            seed_sqlite(database_path)
            store = SqliteMetricsStore(database_path)
            now = datetime(2026, 8, 24, 10, 0, tzinfo=ZoneInfo("Asia/Seoul"))
            open_session = MarketSession(
                country="KR",
                business_date=now.date(),
                is_business_day=True,
                market_open_at=datetime(
                    2026, 8, 24, 9, 0, tzinfo=ZoneInfo("Asia/Seoul")
                ),
                market_close_at=datetime(
                    2026, 8, 24, 15, 30, tzinfo=ZoneInfo("Asia/Seoul")
                ),
            )
            service = MetricsService(
                store,
                clock=lambda: now,
                session_lookup=lambda _: open_session,
            )

            output = service.render()
            store.close()

        self.assertIn("toss_trader_kr_calendar_ok 1", output)
        self.assertIn("toss_trader_kr_intraday_cycle_expected 1", output)


class KrIntradayCycleExpectedTest(unittest.TestCase):
    def test_holiday_and_after_hours_are_not_expected(self) -> None:
        seoul = ZoneInfo("Asia/Seoul")
        holiday = MarketSession(
            country="KR",
            business_date=datetime(2026, 8, 15, tzinfo=seoul).date(),
            is_business_day=False,
            market_open_at=None,
            market_close_at=None,
        )
        session = MarketSession(
            country="KR",
            business_date=datetime(2026, 8, 24, tzinfo=seoul).date(),
            is_business_day=True,
            market_open_at=datetime(2026, 8, 24, 9, 0, tzinfo=seoul),
            market_close_at=datetime(2026, 8, 24, 15, 30, tzinfo=seoul),
        )

        self.assertFalse(
            kr_intraday_cycle_expected(
                holiday, now=datetime(2026, 8, 15, 12, 0, tzinfo=seoul)
            )
        )
        self.assertFalse(
            kr_intraday_cycle_expected(
                session, now=datetime(2026, 8, 24, 16, 0, tzinfo=seoul)
            )
        )
        self.assertTrue(
            kr_intraday_cycle_expected(
                session, now=datetime(2026, 8, 24, 10, 0, tzinfo=seoul)
            )
        )


class FakeMetricsCursor:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.last_query = ""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, query: str) -> None:
        self.last_query = query
        self.executed.append(query)

    def fetchone(self) -> tuple | None:
        if "FROM paper_cycle_runs" in self.last_query:
            return (
                "00000000-0000-0000-0000-000000000001",
                STARTED,
                FINISHED,
                "succeeded",
                "1d",
                1,
                0,
                0,
                0,
                0,
                Decimal("0.01"),
                None,
            )
        return None

    def fetchall(self) -> list[tuple]:
        if "GROUP BY status" in self.last_query:
            return [("succeeded", 1)]
        if "FROM paper_fills" in self.last_query:
            return [
                (
                    "hermes",
                    "005930",
                    "BUY",
                    Decimal(1),
                    Decimal(71000),
                    Decimal(10),
                    Decimal(0),
                )
            ]
        return []


class FakeMetricsConnection:
    def __init__(self) -> None:
        self.cursor_instance = FakeMetricsCursor()
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> FakeMetricsCursor:
        return self.cursor_instance

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class PostgresMetricsStoreTest(unittest.TestCase):
    def test_forces_read_only_connection_and_ends_snapshot_transaction(self) -> None:
        connection = FakeMetricsConnection()
        received: dict[str, object] = {}

        def connect(**kwargs: object) -> FakeMetricsConnection:
            received.update(kwargs)
            return connection

        store = PostgresMetricsStore(
            {
                "host": "postgres.internal",
                "port": 5432,
                "user": "trader",
                "password": "secret@:/value",
                "dbname": "toss_trader",
            },
            connect=connect,
        )

        snapshot = store.snapshot(generated_at=FINISHED)
        store.close()

        self.assertEqual(received["options"], "-c default_transaction_read_only=on")
        self.assertEqual(received["connect_timeout"], 5)
        hermes = snapshot.paper_portfolios["hermes"]
        self.assertEqual(hermes.fill_count, 1)
        self.assertEqual(hermes.position_quantities, {"005930": Decimal(1)})
        self.assertEqual(hermes.cash_change, Decimal(-71010))
        self.assertIn(
            "portfolio_id IN ('rule', 'hermes')",
            connection.cursor_instance.executed[-1],
        )
        self.assertEqual(connection.rollbacks, 1)
        self.assertTrue(connection.closed)


class MetricsHttpServerTest(unittest.TestCase):
    def test_builds_prometheus_http_response(self) -> None:
        status, content_type, body = metrics_response(
            "/metrics?source=test", lambda: "test_metric 1\n"
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, b"test_metric 1\n")
        self.assertEqual(content_type, "text/plain; version=0.0.4; charset=utf-8")

    def test_health_fails_closed_when_database_query_fails(self) -> None:
        def fail() -> str:
            raise RuntimeError("database unavailable")

        status, _, body = metrics_response("/healthz", fail)

        self.assertEqual(status, 503)
        self.assertEqual(body, b"metrics unavailable\n")


if __name__ == "__main__":
    unittest.main()
