from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from .models import Candle, Side
from .momentum_shadow import evaluate_momentum_shadow_outcome
from .paper import _position_accountings

SEOUL = ZoneInfo("Asia/Seoul")
PORTFOLIOS = ("rule", "hermes")
PRICE_TREND_POINTS = 63

_NAMES_SQL = """
    SELECT symbol, display_name
    FROM market_symbols
    ORDER BY symbol
"""
_TRENDS_SQL = """
    SELECT symbol, timestamp, close_price
    FROM (
        SELECT symbol, timestamp, close_price,
               ROW_NUMBER() OVER (
                   PARTITION BY symbol
                   ORDER BY timestamp DESC
               ) AS recency
        FROM market_candles
        WHERE interval = '1d' AND symbol = ANY(%s)
    ) AS ranked
    WHERE recency <= 200
    ORDER BY symbol, timestamp
"""
_HERMES_LOGS_SQL = """
    SELECT run_id, run_type, status, stage, started_at,
           finished_at, prompt_tokens, completion_tokens,
           total_tokens, error, details
    FROM automation_run_logs
    WHERE run_type IN (
        'hermes_trade', 'market_scan', 'daily',
        'hourly_market_watch'
    )
    ORDER BY finished_at DESC, run_id DESC
    LIMIT 200
"""
# Only the briefing kind is read from the panel context, which is large.
_PANELS_SQL = """
    SELECT p.panel_id, p.status, p.created_at, p.finished_at,
           jsonb_build_object('briefing', p.context->'briefing'), p.error,
           o.stage, o.role, o.provider, o.model, o.content,
           o.started_at, o.finished_at,
           o.prompt_tokens, o.completion_tokens, o.total_tokens
    FROM daily_analysis_panels p
    LEFT JOIN daily_analysis_opinions o ON p.panel_id = o.panel_id
    ORDER BY p.created_at DESC, o.finished_at DESC
    LIMIT 300
"""


class PostgresPaperTimelineStore:
    def __init__(
        self,
        connection_parameters: Mapping[str, str | int],
        *,
        initial_cash: Decimal,
        connect: Callable[..., Any] | None = None,
        database_error: type[Exception] | None = None,
    ) -> None:
        required = {"host", "port", "user", "password", "dbname"}
        missing = sorted(required - connection_parameters.keys())
        if missing:
            raise ValueError(f"missing PostgreSQL parameters: {', '.join(missing)}")
        if connect is None:
            try:
                import psycopg
            except ImportError as error:
                raise RuntimeError(
                    "PostgreSQL support requires: pip install 'toss-trader[postgres]'"
                ) from error
            connect = psycopg.connect
            database_error = psycopg.Error
        self._connect = connect
        self._database_error = database_error or Exception
        self._parameters = {name: connection_parameters[name] for name in required}
        self._initial_cash = initial_cash

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        try:
            connection = self._connect(
                **self._parameters,
                application_name="toss-paper-timeline",
                connect_timeout=5,
                options=(
                    "-c default_transaction_read_only=on "
                    "-c statement_timeout=10000 "
                    "-c idle_in_transaction_session_timeout=10000"
                ),
            )
            try:
                with connection.cursor() as cursor:
                    yield cursor
            finally:
                connection.close()
        except self._database_error as error:
            raise RuntimeError("PostgreSQL paper timeline query failed") from error

    def payload(
        self, view: str | None = None, trading_date: date | None = None
    ) -> dict[str, Any]:
        """Return the full payload, or only what one screen needs.

        The full payload holds every minute bar and every cycle's symbol states,
        so it grows daily; the web pages ask for a view instead.
        """
        if view is None:
            return self._ledger_payload(full=True)
        if view == "ledger":
            payload = self._ledger_payload(full=False)
            for section in ("cycleTimeline", "hermesConversations", "momentumShadow"):
                del payload[section]
            return payload
        if view == "hermes":
            return self._hermes_payload()
        day = trading_date or datetime.now(SEOUL).date()
        if view == "minute":
            return self._minute_payload(day)
        if view == "hunter":
            return self._hunter_payload(day)
        if view == "cycles":
            return self._cycles_payload(day)
        raise ValueError(f"unknown timeline view: {view}")

    def _hermes_payload(self) -> dict[str, Any]:
        with self._cursor() as cursor:
            names = _names(_select(cursor, _NAMES_SQL))
            log_rows = _select(cursor, _HERMES_LOGS_SQL)
            panel_rows = _select(cursor, _PANELS_SQL)
        return {
            "meta": _view_meta(),
            "hermesConversations": _hermes_conversations(
                log_rows, names, panel_rows=panel_rows
            ),
        }

    def _minute_payload(self, day: date) -> dict[str, Any]:
        with self._cursor() as cursor:
            minute_rows = _select(
                cursor,
                """
                SELECT symbol, open_price, high_price, low_price,
                       close_price, volume, currency, timestamp
                FROM market_candles
                WHERE symbol = ANY(ARRAY(
                          SELECT DISTINCT symbol FROM paper_fills
                          WHERE portfolio_id IN ('rule', 'hermes')
                      ))
                  AND interval = '1m'
                  AND timestamp >= %s AND timestamp < %s
                ORDER BY timestamp, symbol
                """,
                _day_bounds(day),
            )
        series = _intraday_payload(minute_rows=minute_rows, fills=(), names={})[
            "series"
        ]
        return {"meta": _view_meta(), "intraday": {"series": series}}

    def _hunter_payload(self, day: date) -> dict[str, Any]:
        with self._cursor() as cursor:
            names = _names(_select(cursor, _NAMES_SQL))
            log_rows = _select(
                cursor,
                """
                SELECT run_id, run_type, status, stage, started_at,
                       finished_at, prompt_tokens, completion_tokens,
                       total_tokens, error, details
                FROM automation_run_logs
                WHERE run_type IN ('momentum-shadow', 'momentum-shadow-advice')
                  AND details->>'sessionDate' = %s
                ORDER BY finished_at DESC, run_id DESC
                """,
                (day.isoformat(),),
            )
            symbols, _, _ = _momentum_log_pairs(log_rows)
            minute_rows: Sequence[Sequence[Any]] = ()
            if symbols:
                minute_rows = _select(
                    cursor,
                    """
                    SELECT symbol, open_price, high_price, low_price,
                           close_price, volume, currency, timestamp
                    FROM market_candles
                    WHERE symbol = ANY(%s) AND interval = '1m'
                      AND timestamp >= %s AND timestamp < %s
                    ORDER BY timestamp, symbol
                    """,
                    (symbols, *_day_bounds(day)),
                )
        return {
            "meta": _view_meta(),
            "momentumShadow": _momentum_shadow_timeline(
                log_rows=log_rows, minute_rows=minute_rows, names=names
            ),
        }

    def _cycles_payload(self, day: date) -> dict[str, Any]:
        with self._cursor() as cursor:
            names = _names(_select(cursor, _NAMES_SQL))
            date_rows = _select(
                cursor,
                """
                SELECT DISTINCT (started_at AT TIME ZONE 'Asia/Seoul')::date
                FROM paper_cycle_runs
                WHERE portfolio_id IN ('rule', 'hermes')
                """,
            )
            cycle_rows = _select(
                cursor,
                """
                SELECT portfolio_id, status, interval, started_at,
                       error_message, run_id, finished_at, symbol_count,
                       signal_count, fill_count, failed_count,
                       consecutive_api_errors, daily_return_rate,
                       cycle_insight
                FROM paper_cycle_runs
                WHERE portfolio_id IN ('rule', 'hermes')
                  AND started_at >= %s AND started_at < %s
                ORDER BY started_at
                """,
                _day_bounds(day),
            )
            symbols = _cycle_symbols(cycle_rows)
            trend_rows = _select(cursor, _TRENDS_SQL, (symbols,)) if symbols else ()
        timeline = _cycle_timeline(
            cycle_rows=cycle_rows, names=names, trend_rows=trend_rows
        )
        timeline["dates"] = sorted(row[0].isoformat() for row in date_rows)
        return {"meta": _view_meta(), "cycleTimeline": timeline}

    def _ledger_payload(self, *, full: bool) -> dict[str, Any]:
        mark_rows: Sequence[Sequence[Any]] = ()
        minute_rows: Sequence[Sequence[Any]] = ()
        trend_rows: Sequence[Sequence[Any]] = ()
        hermes_log_rows: Sequence[Sequence[Any]] = ()
        momentum_log_rows: Sequence[Sequence[Any]] = ()
        momentum_minute_rows: Sequence[Sequence[Any]] = ()
        panel_rows: Sequence[Sequence[Any]] = ()
        with self._cursor() as cursor:
            initial_rows = _select(
                cursor,
                """
                SELECT portfolio_id, initial_cash
                FROM paper_portfolios
                WHERE portfolio_id IN ('rule', 'hermes')
                """,
            )
            fill_rows = _select(
                cursor,
                """
                SELECT portfolio_id, signal_id, symbol, side, quantity, price,
                       notional, commission, tax, reason, executed_at
                FROM paper_fills
                WHERE portfolio_id IN ('rule', 'hermes')
                ORDER BY executed_at, fill_sequence
                """,
            )
            risk_rows = _select(
                cursor,
                """
                SELECT portfolio_id, signal_id, symbol, side,
                       signal_reason, approved, violations, evaluated_at
                FROM paper_risk_decisions
                WHERE portfolio_id IN ('rule', 'hermes')
                ORDER BY evaluated_at DESC, decision_id DESC
                """,
            )
            advice_rows = _select(
                cursor,
                """
                SELECT status, error, details, finished_at
                FROM automation_run_logs
                WHERE run_type = 'hermes_trade'
                  AND details->>'portfolioId' = 'hermes'
                ORDER BY finished_at DESC, run_id DESC
                """,
            )
            symbols = sorted({str(row[2]) for row in fill_rows})
            if symbols:
                first_fill_start = (
                    min(_datetime(row[10]) for row in fill_rows)
                    .astimezone(SEOUL)
                    .replace(hour=0, minute=0, second=0, microsecond=0)
                )
                prior_daily_start = first_fill_start - timedelta(days=30)
                # A day needs its last mark and the PRICE_TREND_POINTS before
                # it, so earlier bars of that day are never read.
                mark_rows = _select(
                    cursor,
                    """
                    SELECT c.symbol, s.display_name, c.close_price,
                           c.currency, c.timestamp
                    FROM (
                        SELECT symbol, close_price, currency, timestamp, interval,
                               ROW_NUMBER() OVER (
                                   PARTITION BY symbol,
                                       (timestamp AT TIME ZONE 'Asia/Seoul')::date
                                   ORDER BY timestamp DESC,
                                       CASE interval WHEN '1m' THEN 1 ELSE 0 END DESC
                               ) AS recency
                        FROM market_candles
                        WHERE symbol = ANY(%s)
                          AND (
                              (interval = '1m' AND timestamp >= %s)
                              OR (interval = '1d' AND timestamp >= %s)
                          )
                    ) AS c
                    LEFT JOIN market_symbols AS s ON s.symbol = c.symbol
                    WHERE c.recency <= %s
                    ORDER BY c.timestamp, c.symbol,
                             CASE c.interval WHEN '1m' THEN 1 ELSE 0 END
                    """,
                    (symbols, first_fill_start, prior_daily_start, PRICE_TREND_POINTS),
                )
                if full:
                    minute_rows = _select(
                        cursor,
                        """
                        SELECT symbol, open_price, high_price, low_price,
                               close_price, volume, currency, timestamp
                        FROM market_candles
                        WHERE symbol = ANY(%s) AND interval = '1m'
                          AND timestamp >= %s
                        ORDER BY timestamp, symbol
                        """,
                        (symbols, first_fill_start),
                    )
            name_rows = _select(cursor, _NAMES_SQL)
            cycle_rows = _select(
                cursor,
                f"""
                SELECT portfolio_id, status, interval, started_at,
                       error_message, run_id, finished_at, symbol_count,
                       signal_count, fill_count, failed_count,
                       consecutive_api_errors, daily_return_rate
                       {", cycle_insight" if full else ""}
                FROM paper_cycle_runs
                WHERE portfolio_id IN ('rule', 'hermes')
                ORDER BY started_at
                """,
            )
            if full:
                universe_symbols = _cycle_symbols(cycle_rows)
                if universe_symbols:
                    trend_rows = _select(cursor, _TRENDS_SQL, (universe_symbols,))
                hermes_log_rows = _select(cursor, _HERMES_LOGS_SQL)
                momentum_log_rows = _select(
                    cursor,
                    """
                    SELECT run_id, run_type, status, stage, started_at,
                           finished_at, prompt_tokens, completion_tokens,
                           total_tokens, error, details
                    FROM automation_run_logs
                    WHERE run_type IN (
                        'momentum-shadow', 'momentum-shadow-advice'
                    )
                    ORDER BY finished_at DESC, run_id DESC
                    LIMIT 200
                    """,
                )
                pair_symbols, day_starts, day_ends = _momentum_log_pairs(
                    momentum_log_rows
                )
                if pair_symbols:
                    momentum_minute_rows = _select(
                        cursor,
                        """
                        SELECT c.symbol, c.open_price, c.high_price, c.low_price,
                               c.close_price, c.volume, c.currency, c.timestamp
                        FROM (
                            SELECT unnest(%s::text[]) AS symbol,
                                   unnest(%s::timestamptz[]) AS day_start,
                                   unnest(%s::timestamptz[]) AS day_end
                        ) AS scope
                        JOIN market_candles AS c
                          ON c.symbol = scope.symbol
                         AND c.interval = '1m'
                         AND c.timestamp >= scope.day_start
                         AND c.timestamp < scope.day_end
                        ORDER BY c.timestamp, c.symbol
                        """,
                        (pair_symbols, day_starts, day_ends),
                    )
                panel_rows = _select(cursor, _PANELS_SQL)
        return build_paper_timeline(
            initial_rows=initial_rows,
            fill_rows=fill_rows,
            mark_rows=mark_rows,
            cycle_rows=cycle_rows,
            risk_rows=risk_rows,
            advice_rows=advice_rows,
            name_rows=name_rows,
            minute_rows=minute_rows,
            trend_rows=trend_rows,
            hermes_log_rows=hermes_log_rows,
            momentum_log_rows=momentum_log_rows,
            momentum_minute_rows=momentum_minute_rows,
            panel_rows=panel_rows,
            default_initial_cash=self._initial_cash,
        )


def _select(
    cursor: Any, query: str, parameters: Sequence[Any] | None = None
) -> Sequence[Sequence[Any]]:
    cursor.execute(query, parameters)
    return cursor.fetchall()


def _names(rows: Sequence[Sequence[Any]]) -> dict[str, str]:
    return {
        str(symbol): str(display_name)
        for symbol, display_name in rows
        if display_name is not None
    }


def _day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=SEOUL)
    return start, start + timedelta(days=1)


def _view_meta() -> dict[str, Any]:
    return {"readOnly": True, "generatedAt": datetime.now(UTC).isoformat()}


def build_paper_timeline(
    *,
    initial_rows: Sequence[Sequence[Any]],
    fill_rows: Sequence[Sequence[Any]],
    mark_rows: Sequence[Sequence[Any]],
    cycle_rows: Sequence[Sequence[Any]],
    risk_rows: Sequence[Sequence[Any]] = (),
    advice_rows: Sequence[Sequence[Any]] = (),
    name_rows: Sequence[Sequence[Any]] = (),
    minute_rows: Sequence[Sequence[Any]] = (),
    trend_rows: Sequence[Sequence[Any]] = (),
    hermes_log_rows: Sequence[Sequence[Any]] = (),
    momentum_log_rows: Sequence[Sequence[Any]] = (),
    momentum_minute_rows: Sequence[Sequence[Any]] = (),
    panel_rows: Sequence[Sequence[Any]] = (),
    default_initial_cash: Decimal,
) -> dict[str, Any]:
    initial_cash = {
        str(portfolio_id): Decimal(value)
        for portfolio_id, value in initial_rows
        if str(portfolio_id) in PORTFOLIOS
    }
    fills = [_fill(row) for row in fill_rows if str(row[0]) in PORTFOLIOS]
    cycle_dates = {
        _datetime(row[3]).astimezone(SEOUL).date()
        for row in cycle_rows
        if str(row[0]) in PORTFOLIOS
    }
    if fills:
        first_date = min(item["executedAt"].astimezone(SEOUL).date() for item in fills)
    elif cycle_dates:
        first_date = min(cycle_dates)
    else:
        first_date = datetime.now(SEOUL).date()
    daily_marks: dict[date, dict[str, dict[str, Any]]] = {}
    mark_history: dict[str, list[dict[str, Any]]] = {}
    names: dict[str, str] = {}
    names.update(
        {
            str(symbol): str(display_name)
            for symbol, display_name in name_rows
            if display_name is not None
        }
    )
    currencies: set[str] = set()
    for row in mark_rows:
        timestamp = _datetime(row[4])
        trading_date = timestamp.astimezone(SEOUL).date()
        currency = str(row[3]).upper()
        currencies.add(currency)
        symbol = str(row[0])
        name = str(row[1]) if row[1] is not None else None
        if name:
            names[symbol] = name
        mark = {
            "symbol": str(row[0]),
            "name": name,
            "price": Decimal(row[2]),
            "currency": currency,
            "markedAt": timestamp,
        }
        mark_history.setdefault(symbol, []).append(mark)
        if trading_date >= first_date:
            daily_marks.setdefault(trading_date, {})[symbol] = mark
    dates = sorted({*daily_marks, *cycle_dates, first_date})
    dates = [trading_date for trading_date in dates if trading_date >= first_date]
    if not dates:
        dates = [first_date]
    latest_marks = {
        symbol: max(
            (
                mark
                for mark in history
                if mark["markedAt"].astimezone(SEOUL).date() < first_date
            ),
            key=lambda mark: mark["markedAt"],
        )
        for symbol, history in mark_history.items()
        if any(
            mark["markedAt"].astimezone(SEOUL).date() < first_date for mark in history
        )
    }
    portfolios = {
        portfolio_id: _portfolio_days(
            portfolio_id=portfolio_id,
            dates=dates,
            fills=fills,
            cycle_rows=cycle_rows,
            daily_marks=daily_marks,
            latest_marks=latest_marks,
            mark_history=mark_history,
            names=names,
            initial_cash=initial_cash.get(portfolio_id, default_initial_cash),
        )
        for portfolio_id in PORTFOLIOS
    }
    comparison = []
    for index, trading_date in enumerate(dates):
        rule = portfolios["rule"]["days"][index]
        hermes = portfolios["hermes"]["days"][index]
        comparison.append(
            {
                "date": trading_date.isoformat(),
                "equityDelta": str(hermes["equity"] - rule["equity"]),
                "returnRateDelta": str(
                    hermes["totalReturnRate"] - rule["totalReturnRate"]
                ),
            }
        )
    symbols = [
        {"symbol": symbol, "name": names.get(symbol)}
        for symbol in sorted(
            {str(row[2]) for row in fill_rows} | {str(row[2]) for row in risk_rows}
        )
    ]
    return {
        "meta": {
            "title": "Rule / Hermes Paper Timeline",
            "scope": "paper-only",
            "timezone": "Asia/Seoul",
            "currency": next(iter(currencies), "KRW"),
            "symbols": symbols,
            "dates": [item.isoformat() for item in dates],
            "readOnly": True,
            "generatedAt": datetime.now(UTC).isoformat(),
        },
        "portfolios": portfolios,
        "comparison": comparison,
        "decisions": _decision_events(
            fills=fills,
            risk_rows=risk_rows,
            advice_rows=advice_rows,
            names=names,
        ),
        "intraday": _intraday_payload(
            minute_rows=minute_rows,
            fills=fills,
            names=names,
        ),
        "cycleTimeline": _cycle_timeline(
            cycle_rows=cycle_rows,
            names=names,
            trend_rows=trend_rows,
        ),
        "hermesConversations": _hermes_conversations(
            hermes_log_rows, names, panel_rows=panel_rows
        ),
        "momentumShadow": _momentum_shadow_timeline(
            log_rows=momentum_log_rows,
            minute_rows=momentum_minute_rows,
            names=names,
        ),
        "errors": _error_events(
            cycle_rows=cycle_rows,
            advice_rows=advice_rows,
            names=names,
        ),
    }


def _momentum_log_pairs(
    rows: Sequence[Sequence[Any]],
) -> tuple[list[str], list[datetime], list[datetime]]:
    pairs: dict[tuple[str, date], None] = {}
    for row in rows:
        if len(row) < 11 or str(row[1]) != "momentum-shadow":
            continue
        if str(row[2]) != "succeeded":
            continue
        details = _json_mapping(row[10])
        try:
            session_date = date.fromisoformat(str(details.get("sessionDate")))
        except ValueError:
            continue
        selected = details.get("selected")
        if not isinstance(selected, Sequence) or isinstance(selected, (str, bytes)):
            continue
        for item in selected:
            if isinstance(item, Mapping) and item.get("symbol"):
                pairs[(str(item["symbol"]), session_date)] = None
    symbols: list[str] = []
    day_starts: list[datetime] = []
    day_ends: list[datetime] = []
    for symbol, session_date in pairs:
        start = datetime.combine(session_date, datetime.min.time(), tzinfo=SEOUL)
        symbols.append(symbol)
        day_starts.append(start)
        day_ends.append(start + timedelta(days=1))
    return symbols, day_starts, day_ends


def _momentum_log_scope(
    rows: Sequence[Sequence[Any]],
) -> tuple[list[str], datetime | None]:
    symbols: dict[str, None] = {}
    session_dates: list[date] = []
    for row in rows:
        if len(row) < 11 or str(row[1]) != "momentum-shadow":
            continue
        details = _json_mapping(row[10])
        try:
            session_dates.append(date.fromisoformat(str(details.get("sessionDate"))))
        except ValueError:
            continue
        selected = details.get("selected")
        if not isinstance(selected, Sequence) or isinstance(selected, (str, bytes)):
            continue
        for item in selected:
            if isinstance(item, Mapping) and item.get("symbol"):
                symbols[str(item["symbol"])] = None
    if not session_dates:
        return list(symbols), None
    return (
        list(symbols),
        datetime.combine(min(session_dates), datetime.min.time(), tzinfo=SEOUL),
    )


def _momentum_shadow_timeline(
    *,
    log_rows: Sequence[Sequence[Any]],
    minute_rows: Sequence[Sequence[Any]],
    names: Mapping[str, str],
) -> dict[str, Any]:
    advice_by_date: dict[str, dict[str, Any]] = {}
    evaluations: dict[str, tuple[Sequence[Any], Mapping[str, Any]]] = {}
    for row in log_rows:
        if len(row) < 11:
            continue
        run_type = str(row[1])
        status = str(row[2])
        details = _json_mapping(row[10])
        session_date = str(details.get("sessionDate") or "")
        if not session_date:
            continue
        if run_type == "momentum-shadow" and status == "succeeded":
            evaluations.setdefault(session_date, (row, details))
        elif run_type == "momentum-shadow-advice" and status == "succeeded":
            advice_by_date.setdefault(session_date, {})
            decisions = details.get("decisions")
            if isinstance(decisions, Sequence) and not isinstance(
                decisions, (str, bytes)
            ):
                for decision in decisions:
                    if isinstance(decision, Mapping) and decision.get("symbol"):
                        advice_by_date[session_date].setdefault(
                            str(decision["symbol"]),
                            {
                                "verdict": decision.get("verdict"),
                                "rationale": decision.get("rationale"),
                                "promptTokens": int(row[6] or 0),
                                "completionTokens": int(row[7] or 0),
                                "totalTokens": int(row[8] or 0),
                            },
                        )
    candles_by_date_symbol: dict[tuple[str, str], list[Candle]] = {}
    for row in minute_rows:
        timestamp = _datetime(row[7])
        symbol = str(row[0])
        key = (timestamp.astimezone(SEOUL).date().isoformat(), symbol)
        candles_by_date_symbol.setdefault(key, []).append(
            Candle(
                symbol=symbol,
                interval="1m",
                timestamp=timestamp,
                open_price=Decimal(row[1]),
                high_price=Decimal(row[2]),
                low_price=Decimal(row[3]),
                close_price=Decimal(row[4]),
                volume=Decimal(row[5]),
                currency=str(row[6]),
            )
        )
    sessions = []
    for session_date, (row, details) in sorted(evaluations.items()):
        selected = details.get("selected")
        candidates = []
        if isinstance(selected, Sequence) and not isinstance(selected, (str, bytes)):
            for raw_candidate in selected:
                if not isinstance(raw_candidate, Mapping):
                    continue
                candidate = dict(raw_candidate)
                symbol = str(candidate.get("symbol") or "")
                try:
                    outcome = evaluate_momentum_shadow_outcome(
                        candidate,
                        candles_by_date_symbol.get((session_date, symbol), ()),
                    )
                except (TypeError, ValueError) as error:
                    outcome = {"status": "invalid-plan", "error": str(error)}
                candidates.append(
                    {
                        **candidate,
                        "name": names.get(symbol),
                        "hermes": advice_by_date.get(session_date, {}).get(symbol),
                        "outcome": outcome,
                    }
                )
        returns = [
            Decimal(str(item["outcome"]["returnRate"]))
            for item in candidates
            if item["outcome"].get("returnRate") is not None
        ]
        approved_returns = [
            Decimal(str(item["outcome"]["returnRate"]))
            for item in candidates
            if item.get("hermes", {}).get("verdict") == "approve"
            and item["outcome"].get("returnRate") is not None
        ]
        sessions.append(
            {
                "sessionDate": session_date,
                "ruleVersion": details.get("ruleVersion"),
                "evaluatedAt": _datetime(row[5]).isoformat(),
                "candidateCount": len(candidates),
                "meanReturnRate": str(sum(returns, Decimal(0)) / len(returns))
                if returns
                else None,
                "hermesApprovedCount": sum(
                    item.get("hermes", {}).get("verdict") == "approve"
                    for item in candidates
                ),
                "hermesApprovedMeanReturnRate": str(
                    sum(approved_returns, Decimal(0)) / len(approved_returns)
                )
                if approved_returns
                else None,
                "targetCount": sum(
                    item["outcome"].get("status") == "target"
                    for item in candidates
                ),
                "stoppedCount": sum(
                    item["outcome"].get("status") == "stopped"
                    for item in candidates
                ),
                "candidates": candidates,
            }
        )
    return {"sessions": sessions}


def _cycle_timeline(
    *,
    cycle_rows: Sequence[Sequence[Any]],
    names: Mapping[str, str],
    trend_rows: Sequence[Sequence[Any]],
) -> dict[str, Any]:
    runs = []
    for row in cycle_rows:
        if str(row[0]) not in PORTFOLIOS:
            continue
        started_at = _datetime(row[3])
        finished_at = (
            _datetime(row[6]) if len(row) > 6 and row[6] is not None else None
        )
        insight = _json_mapping(row[13]) if len(row) > 13 else {}
        raw_states = insight.get("symbols")
        symbol_states = []
        if isinstance(raw_states, Sequence) and not isinstance(
            raw_states, (str, bytes)
        ):
            for raw_state in raw_states:
                if not isinstance(raw_state, Mapping):
                    continue
                symbol = str(raw_state.get("symbol") or "")
                symbol_states.append(
                    {
                        "symbol": symbol,
                        "name": names.get(symbol),
                        "reason": raw_state.get("reason"),
                        "skipReason": raw_state.get("skipReason"),
                        "error": raw_state.get("error"),
                        "fillSide": raw_state.get("fillSide"),
                        "dailyCandidate": bool(raw_state.get("dailyCandidate")),
                    }
                )
        runs.append(
            {
                "runId": str(row[5]) if len(row) > 5 else None,
                "portfolioId": str(row[0]),
                "status": str(row[1]),
                "interval": str(row[2]),
                "startedAt": started_at.isoformat(),
                "finishedAt": finished_at.isoformat() if finished_at else None,
                "durationMs": (
                    int((finished_at - started_at).total_seconds() * 1000)
                    if finished_at
                    else None
                ),
                "symbolCount": int(row[7]) if len(row) > 7 else 0,
                "signalCount": int(row[8]) if len(row) > 8 else 0,
                "fillCount": int(row[9]) if len(row) > 9 else 0,
                "failedCount": int(row[10]) if len(row) > 10 else 0,
                "consecutiveApiErrors": int(row[11]) if len(row) > 11 else 0,
                "dailyReturnRate": str(row[12]) if len(row) > 12 else "0",
                "error": str(row[4]) if len(row) > 4 and row[4] is not None else None,
                "idleReason": insight.get("idleReason"),
                "newBuysAllowed": insight.get("newBuysAllowed"),
                "funnel": _mapping_or_empty(insight.get("funnel")),
                "reasons": _mapping_or_empty(insight.get("reasons")),
                "correction": _mapping_or_empty(insight.get("correction")),
                "symbolStates": symbol_states,
            }
        )
    runs.sort(
        key=lambda item: (str(item["startedAt"]), str(item["portfolioId"])),
        reverse=True,
    )
    trends: dict[str, list[dict[str, str]]] = {}
    for symbol, timestamp, close_price in trend_rows:
        trends.setdefault(str(symbol), []).append(
            {
                "timestamp": _datetime(timestamp).isoformat(),
                "close": str(close_price),
            }
        )
    return {"runs": runs, "trends": trends}


def _cycle_symbols(cycle_rows: Sequence[Sequence[Any]]) -> list[str]:
    symbols: dict[str, None] = {}
    for row in cycle_rows:
        insight = _json_mapping(row[13]) if len(row) > 13 else {}
        raw_states = insight.get("symbols")
        if not isinstance(raw_states, Sequence) or isinstance(raw_states, (str, bytes)):
            continue
        for state in raw_states:
            if not isinstance(state, Mapping):
                continue
            symbol = str(state.get("symbol") or "")
            if symbol:
                symbols[symbol] = None
    return list(symbols)


def _portfolio_days(
    *,
    portfolio_id: str,
    dates: Sequence[date],
    fills: Sequence[dict[str, Any]],
    cycle_rows: Sequence[Sequence[Any]],
    daily_marks: Mapping[date, Mapping[str, dict[str, Any]]],
    latest_marks: dict[str, dict[str, Any]],
    mark_history: Mapping[str, Sequence[dict[str, Any]]],
    names: Mapping[str, str],
    initial_cash: Decimal,
) -> dict[str, Any]:
    portfolio_fills = [item for item in fills if item["portfolioId"] == portfolio_id]
    cumulative: list[dict[str, Any]] = []
    days = []
    cash = initial_cash
    mark_state: dict[str, dict[str, Any]] = dict(latest_marks)
    mark_times = {
        symbol: [point["markedAt"] for point in history]
        for symbol, history in mark_history.items()
    }
    cycles_by_date: dict[date, list[Sequence[Any]]] = {}
    for row in cycle_rows:
        if str(row[0]) == portfolio_id:
            cycle_date = _datetime(row[3]).astimezone(SEOUL).date()
            cycles_by_date.setdefault(cycle_date, []).append(row)
    for trading_date in dates:
        day_end = datetime.combine(trading_date, datetime.max.time(), SEOUL)
        mark_state.update(daily_marks.get(trading_date, {}))
        day_fills = [
            item
            for item in portfolio_fills
            if item["executedAt"].astimezone(SEOUL).date() == trading_date
        ]
        for item in day_fills:
            cumulative.append(item)
            costs = item["commission"] + item["tax"]
            cash += (
                -item["notional"] - costs
                if item["side"] is Side.BUY
                else item["notional"] - costs
            )
        accounting_rows = [
            (
                item["symbol"],
                item["side"].value,
                item["quantity"],
                item["notional"],
                item["commission"],
                item["tax"],
            )
            for item in cumulative
        ]
        accountings = _position_accountings(accounting_rows)
        positions = []
        market_value = Decimal(0)
        unrealized_pnl = Decimal(0)
        for symbol, accounting in sorted(accountings.items()):
            if accounting.quantity == 0:
                continue
            mark = mark_state.get(symbol)
            trend_end = bisect_right(mark_times.get(symbol, []), day_end)
            price = Decimal(mark["price"]) if mark else Decimal(0)
            value = accounting.quantity * price
            unrealized = value - accounting.cost_basis
            market_value += value
            unrealized_pnl += unrealized
            positions.append(
                {
                    "symbol": symbol,
                    "name": mark.get("name") if mark else None,
                    "quantity": str(accounting.quantity),
                    "averageCost": str(accounting.cost_basis / accounting.quantity),
                    "marketPrice": str(price),
                    "marketValue": str(value),
                    "realizedPnl": str(accounting.realized_pnl),
                    "unrealizedPnl": str(unrealized),
                    "totalCosts": str(accounting.total_costs),
                    "markedAt": (
                        mark["markedAt"].isoformat() if mark is not None else None
                    ),
                    "priceTrend": [
                        {
                            "at": point["markedAt"].isoformat(),
                            "price": str(point["price"]),
                        }
                        for point in mark_history.get(symbol, ())[
                            max(0, trend_end - PRICE_TREND_POINTS) : trend_end
                        ]
                    ],
                }
            )
        realized_pnl = sum(
            (item.realized_pnl for item in accountings.values()), start=Decimal(0)
        )
        total_costs = sum(
            (item.total_costs for item in accountings.values()), start=Decimal(0)
        )
        equity = cash + market_value
        cycles = cycles_by_date.get(trading_date, [])
        days.append(
            {
                "date": trading_date.isoformat(),
                "capturedAt": max(
                    (
                        mark["markedAt"]
                        for mark in mark_state.values()
                        if mark["markedAt"].astimezone(SEOUL).date() <= trading_date
                    ),
                    default=datetime.combine(trading_date, datetime.min.time(), SEOUL),
                ).isoformat(),
                "cash": cash,
                "positionMarketValue": market_value,
                "equity": equity,
                "totalReturnRate": equity / initial_cash - Decimal(1),
                "realizedPnl": realized_pnl,
                "unrealizedPnl": unrealized_pnl,
                "totalCosts": total_costs,
                "positions": positions,
                "trades": [_public_fill(item, names) for item in day_fills],
                "cycles": {
                    "count": len(cycles),
                    "succeeded": sum(str(row[1]) == "succeeded" for row in cycles),
                    "failed": sum(str(row[1]) != "succeeded" for row in cycles),
                    "intervals": sorted({str(row[2]) for row in cycles}),
                },
            }
        )
    return {
        "id": portfolio_id,
        "label": "Rule" if portfolio_id == "rule" else "Hermes",
        "initialCash": str(initial_cash),
        "days": days,
    }


def _fill(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "portfolioId": str(row[0]),
        "signalId": str(row[1]),
        "symbol": str(row[2]),
        "side": Side(str(row[3])),
        "quantity": Decimal(row[4]),
        "price": Decimal(row[5]),
        "notional": Decimal(row[6]),
        "commission": Decimal(row[7]),
        "tax": Decimal(row[8]),
        "reason": str(row[9]),
        "executedAt": _datetime(row[10]),
    }


def _public_fill(item: Mapping[str, Any], names: Mapping[str, str]) -> dict[str, Any]:
    return {
        "portfolioId": item["portfolioId"],
        "symbol": item["symbol"],
        "signalId": item["signalId"],
        "name": names.get(str(item["symbol"])),
        "side": item["side"].value,
        "executedAt": item["executedAt"].isoformat(),
        "price": str(item["price"]),
        "quantity": str(item["quantity"]),
        "commission": str(item["commission"]),
        "tax": str(item["tax"]),
        "realizedPnl": "0",
        "reason": item["reason"],
    }


def _decision_events(
    *,
    fills: Sequence[Mapping[str, Any]],
    risk_rows: Sequence[Sequence[Any]],
    advice_rows: Sequence[Sequence[Any]],
    names: Mapping[str, str],
) -> list[dict[str, Any]]:
    fills_by_signal = {str(item["signalId"]): item for item in fills}
    advice_by_signal: dict[str, dict[str, Any]] = {}
    for status, error, raw_details, finished_at in advice_rows:
        details = _json_mapping(raw_details)
        signal_id = details.get("signalId")
        if not isinstance(signal_id, str) or signal_id in advice_by_signal:
            continue
        advice_by_signal[signal_id] = {
            "status": str(status),
            "approved": details.get("approved"),
            "rationale": details.get("rationale"),
            "error": str(error) if error is not None else None,
            "finishedAt": _datetime(finished_at).isoformat(),
        }
    events = []
    for row in risk_rows:
        portfolio_id = str(row[0])
        signal_id = str(row[1])
        symbol = str(row[2])
        side = Side(str(row[3]))
        approved = bool(row[5])
        violations = _string_list(row[6])
        fill = fills_by_signal.get(signal_id)
        if fill is not None:
            outcome = "bought" if side is Side.BUY else "sold"
        elif not approved:
            outcome = "rejected"
        else:
            outcome = "approved-not-filled"
        events.append(
            {
                "portfolioId": portfolio_id,
                "signalId": signal_id,
                "symbol": symbol,
                "name": names.get(symbol),
                "side": side.value,
                "outcome": outcome,
                "signalReason": str(row[4]),
                "riskApproved": approved,
                "violations": violations,
                "hermes": advice_by_signal.get(signal_id),
                "evaluatedAt": _datetime(row[7]).isoformat(),
                "executedAt": (
                    fill["executedAt"].isoformat() if fill is not None else None
                ),
            }
        )
    return events


HERMES_KIND_LABELS = {
    "hermes_trade": "종목 판단",
    "market_scan": "장전 분석",
    "hourly_market_watch": "시간별 감시",
    "hourly": "시간별 감시",
    "midday": "중간 분석",
    "daily": "마감 분석",
}


def _hermes_conversations(
    rows: Sequence[Sequence[Any]],
    names: Mapping[str, str],
    *,
    panel_rows: Sequence[Sequence[Any]] = (),
) -> list[dict[str, Any]]:
    conversations = []
    panels_by_id: dict[str, dict[str, Any]] = {}
    for row in panel_rows:
        panel_id = str(row[0])
        if panel_id not in panels_by_id:
            context = _json_mapping(row[4]) if len(row) > 4 else {}
            briefing = _json_mapping(context.get("briefing"))
            briefing_kind = str(briefing.get("kind") or "")
            created_at = _datetime(row[2])
            created_seoul = created_at.astimezone(SEOUL)
            if briefing_kind == "hourly":
                run_type = "hourly"
            else:
                is_midday = briefing_kind == "midday" or created_seoul.hour < 15
                run_type = "midday" if is_midday else "daily"
            finished_at = (
                _datetime(row[3])
                if len(row) > 3 and row[3] is not None
                else created_at
            )
            panels_by_id[panel_id] = {
                "runId": panel_id,
                "runType": run_type,
                "kind": HERMES_KIND_LABELS.get(run_type, run_type),
                "status": str(row[1]),
                "stage": "completed",
                "startedAt": created_at.isoformat(),
                "finishedAt": finished_at.isoformat(),
                "promptTokens": 0,
                "completionTokens": 0,
                "totalTokens": 0,
                "error": str(row[5]) if len(row) > 5 and row[5] is not None else None,
                "symbol": None,
                "name": None,
                "side": None,
                "approved": None,
                "assistant": None,
            }
        if len(row) > 6 and row[6] is not None:
            stage = str(row[6])
            content = (
                str(row[10] or "").strip()
                if len(row) > 10 and row[10] is not None
                else ""
            )
            if len(row) > 13:
                panels_by_id[panel_id]["promptTokens"] += int(row[13] or 0)
            if len(row) > 14:
                panels_by_id[panel_id]["completionTokens"] += int(row[14] or 0)
            if len(row) > 15:
                panels_by_id[panel_id]["totalTokens"] += int(row[15] or 0)
            if content and (
                stage == "judge:hermes"
                or not panels_by_id[panel_id]["assistant"]
            ):
                panels_by_id[panel_id]["assistant"] = content

    for panel in panels_by_id.values():
        panel["bodyMissing"] = panel["assistant"] is None
        conversations.append(panel)

    for row in rows:
        details = _json_mapping(row[10])
        run_type = str(row[1])
        display_run_type = "hourly" if run_type == "hourly_market_watch" else run_type
        symbol = details.get("symbol")
        symbol_text = str(symbol) if symbol is not None else None
        assistant = None
        for key in ("assistant", "rationale", "analysis", "opinion"):
            value = details.get(key)
            if isinstance(value, str) and value.strip():
                assistant = value.strip()
                break
        conversations.append(
            {
                "runId": str(row[0]),
                "runType": display_run_type,
                "kind": HERMES_KIND_LABELS.get(run_type, run_type),
                "status": str(row[2]),
                "stage": str(row[3]),
                "startedAt": _datetime(row[4]).isoformat(),
                "finishedAt": _datetime(row[5]).isoformat(),
                "promptTokens": int(row[6] or 0),
                "completionTokens": int(row[7] or 0),
                "totalTokens": int(row[8] or 0),
                "error": None if row[9] is None else str(row[9]),
                "symbol": symbol_text,
                "name": names.get(symbol_text) if symbol_text else None,
                "side": (
                    str(details["side"]) if details.get("side") is not None else None
                ),
                "approved": details.get("approved")
                if isinstance(details.get("approved"), bool)
                else None,
                "assistant": assistant,
                "bodyMissing": assistant is None,
            }
        )
    conversations.sort(
        key=lambda item: (item["finishedAt"], item["runId"]), reverse=True
    )
    return conversations


def _json_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    return {}


def _mapping_or_empty(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [str(item) for item in value]


def _intraday_payload(
    *,
    minute_rows: Sequence[Sequence[Any]],
    fills: Sequence[Mapping[str, Any]],
    names: Mapping[str, str],
) -> dict[str, Any]:
    series: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for row in minute_rows:
        timestamp = _datetime(row[7])
        trading_date = timestamp.astimezone(SEOUL).date().isoformat()
        symbol = str(row[0])
        series.setdefault(trading_date, {}).setdefault(symbol, []).append(
            {
                "at": timestamp.isoformat(),
                "open": str(row[1]),
                "high": str(row[2]),
                "low": str(row[3]),
                "close": str(row[4]),
                "volume": str(row[5]),
            }
        )
    executions: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for fill in fills:
        trading_date = fill["executedAt"].astimezone(SEOUL).date().isoformat()
        executions.setdefault(trading_date, {}).setdefault(
            str(fill["symbol"]), []
        ).append(_public_fill(fill, names))
    symbols = sorted(
        {str(row[0]) for row in minute_rows} | {str(fill["symbol"]) for fill in fills}
    )
    return {
        "symbols": [
            {"symbol": symbol, "name": names.get(symbol)} for symbol in symbols
        ],
        "dates": sorted(series),
        "series": series,
        "executions": executions,
    }


def _error_events(
    *,
    cycle_rows: Sequence[Sequence[Any]],
    advice_rows: Sequence[Sequence[Any]],
    names: Mapping[str, str],
) -> list[dict[str, Any]]:
    errors = []
    for row in cycle_rows:
        status = str(row[1])
        message = str(row[4]) if len(row) > 4 and row[4] is not None else None
        if status == "succeeded" and message is None:
            continue
        errors.append(
            {
                "portfolioId": str(row[0]),
                "source": "cycle",
                "status": status,
                "interval": str(row[2]),
                "symbol": None,
                "name": None,
                "message": message or f"cycle status: {status}",
                "occurredAt": _datetime(row[3]).isoformat(),
            }
        )
    for status, error, raw_details, finished_at in advice_rows:
        if str(status) == "succeeded" and error is None:
            continue
        details = _json_mapping(raw_details)
        symbol = details.get("symbol")
        symbol_text = str(symbol) if symbol is not None else None
        errors.append(
            {
                "portfolioId": "hermes",
                "source": "hermes",
                "status": str(status),
                "interval": None,
                "symbol": symbol_text,
                "name": names.get(symbol_text) if symbol_text else None,
                "message": str(error) if error is not None else "Hermes 분석 실패",
                "occurredAt": _datetime(finished_at).isoformat(),
            }
        )
    return sorted(errors, key=lambda item: str(item["occurredAt"]), reverse=True)


def _datetime(value: Any) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime) or parsed.tzinfo is None:
        raise ValueError("paper timeline timestamps must include timezone")
    return parsed
