from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from time import sleep
from zoneinfo import ZoneInfo

from .calendar import MarketCalendarService
from .kis_flow import KisInvestorFlowCollector
from .official_data import OfficialDataCollector

SEOUL = ZoneInfo("Asia/Seoul")
KIS_FLOW_AVAILABLE_AT = time(15, 40)

STAGE_ERRORS = (OSError, RuntimeError, TypeError, ValueError)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PitCollectionResult:
    started_at: str
    universe_rows: int
    event_rows: int
    future_sessions: tuple[str, ...]
    flow_rows: int = 0
    flow_status: str = "UNKNOWN_NO_AUTHORIZED_SOURCE"
    flow_failures: tuple[str, ...] = ()


class PitCollectionStageError(RuntimeError):
    """One or more collection stages failed; the other stages still ran."""

    def __init__(
        self, stage_errors: dict[str, str], result: PitCollectionResult
    ) -> None:
        self.stage_errors = dict(stage_errors)
        self.result = result
        failed = "; ".join(
            f"{stage}: {message}" for stage, message in self.stage_errors.items()
        )
        completed = [
            stage
            for stage in ("universe", "events", "flow")
            if stage not in self.stage_errors
        ]
        super().__init__(
            f"PIT stage failed [{failed}] (completed: "
            f"{', '.join(completed) or 'none'})"
        )


def _stage_error_text(error: Exception) -> str:
    return str(error) or type(error).__name__


def future_kr_sessions(
    calendar: MarketCalendarService,
    *,
    start: date,
    count: int = 3,
    request_pause: Callable[[float], None] = sleep,
) -> tuple[date, ...]:
    if count <= 0:
        raise ValueError("count must be positive")
    sessions: list[date] = []
    candidate = start
    for _ in range(14):
        session = calendar.regular_session(
            "KR",
            now=datetime.combine(candidate, time(12), tzinfo=SEOUL),
        )
        if session.is_business_day:
            sessions.append(candidate)
            if len(sessions) == count:
                return tuple(sessions)
        candidate += timedelta(days=1)
        request_pause(0.35)
    raise RuntimeError("Toss calendar did not return enough future KR sessions")


def run_pit_collection(
    collector: OfficialDataCollector,
    calendar: MarketCalendarService,
    *,
    now: datetime,
    lookback_days: int = 14,
    flow_collector: KisInvestorFlowCollector | None = None,
    flow_symbols: tuple[str, ...] | list[str] = (),
) -> PitCollectionResult:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must include a timezone offset")
    if lookback_days <= 0:
        raise ValueError("lookback_days must be positive")
    local_day = now.astimezone(SEOUL).date()
    start = local_day - timedelta(days=lookback_days)
    # Each stage runs even when an earlier one fails, so a single provider
    # outage cannot starve the other first-observed PIT sources.
    stage_errors: dict[str, str] = {}
    universe_rows = 0
    try:
        universe_rows = collector.collect_universe(start=start, end=local_day)
    except STAGE_ERRORS as error:
        logger.exception("PIT universe stage failed")
        stage_errors["universe"] = _stage_error_text(error)
    sessions: tuple[date, ...] = ()
    event_rows = 0
    try:
        sessions = future_kr_sessions(calendar, start=local_day, count=4)
        event_rows = collector.collect_events(
            start=start,
            end=local_day,
            additional_sessions=sessions,
            checkpoint_through=local_day - timedelta(days=1),
        )
    except STAGE_ERRORS as error:
        logger.exception("PIT events stage failed")
        stage_errors["events"] = _stage_error_text(error)
    flow_rows = 0
    flow_status = "UNKNOWN_NO_AUTHORIZED_SOURCE"
    flow_failures: tuple[str, ...] = ()
    if flow_collector is not None:
        try:
            if not flow_symbols:
                raise ValueError("configured KIS flow collector needs symbols")
            session = calendar.regular_session(
                "KR",
                now=datetime.combine(local_day, time(12), tzinfo=SEOUL),
            )
            if not session.is_business_day:
                flow_status = "SKIPPED_MARKET_CLOSED"
            elif now.astimezone(SEOUL).time() < KIS_FLOW_AVAILABLE_AT:
                flow_status = "WAITING_FOR_KIS_1540"
            else:
                flow_rows = flow_collector.collect(
                    symbols=flow_symbols,
                    as_of=local_day,
                    completed_through=local_day,
                    retrieved_at=now.astimezone(UTC),
                    calendar=calendar,
                )
                flow_failures = tuple(getattr(flow_collector, "failures", ()))
                flow_status = (
                    "PARTIAL_FAILURE"
                    if flow_failures
                    else "AVAILABLE_FIRST_OBSERVED"
                )
        except STAGE_ERRORS as error:
            logger.exception("PIT flow stage failed")
            stage_errors["flow"] = _stage_error_text(error)
            flow_status = "FAILED"
    result = PitCollectionResult(
        started_at=now.astimezone(UTC).isoformat(),
        universe_rows=universe_rows,
        event_rows=event_rows,
        future_sessions=tuple(session.isoformat() for session in sessions),
        flow_rows=flow_rows,
        flow_status=flow_status,
        flow_failures=flow_failures,
    )
    if stage_errors:
        raise PitCollectionStageError(stage_errors, result)
    return result


def seconds_until_next_run(
    now: datetime,
    *,
    run_times: tuple[time, ...] = (time(0, 10), time(18, 30)),
) -> float:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must include a timezone offset")
    if not run_times:
        raise ValueError("run_times must not be empty")
    local = now.astimezone(SEOUL)
    targets = sorted(
        datetime.combine(local.date(), run_at, tzinfo=SEOUL)
        for run_at in set(run_times)
    )
    target = next((candidate for candidate in targets if candidate > local), None)
    if target is None:
        target = targets[0] + timedelta(days=1)
    return (target - local).total_seconds()


def serve_pit_collector(
    run_once: Callable[[datetime], PitCollectionResult],
    *,
    once: bool = False,
    report_failure: Callable[[PitCollectionResult], None] | None = None,
    report_exception: Callable[[Exception], None] | None = None,
    error_retry_delay: float = 600.0,
    max_error_attempts: int = 3,
    sleep_fn: Callable[[float], None] = sleep,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    if max_error_attempts <= 0:
        raise ValueError("max_error_attempts must be positive")
    if error_retry_delay <= 0:
        raise ValueError("error_retry_delay must be positive")
    consecutive_failures = 0
    while True:
        try:
            result = run_once(now_fn())
            consecutive_failures = 0
            print(json.dumps(asdict(result), ensure_ascii=False), flush=True)
            if result.flow_failures and report_failure is not None:
                try:
                    report_failure(result)
                except RuntimeError:
                    logger.exception("KIS flow failure alert could not be sent")
            if once:
                return
            sleep_fn(seconds_until_next_run(now_fn()))
        except STAGE_ERRORS as error:
            consecutive_failures += 1
            partial = error.result if isinstance(error, PitCollectionStageError) else None
            if partial is not None:
                print(json.dumps(asdict(partial), ensure_ascii=False), flush=True)
                if partial.flow_failures and report_failure is not None:
                    try:
                        report_failure(partial)
                    except RuntimeError:
                        logger.exception("KIS flow failure alert could not be sent")
            retries_exhausted = consecutive_failures >= max_error_attempts
            logger.exception(
                "PIT collector run failed (attempt %d/%d)",
                consecutive_failures,
                max_error_attempts,
            )
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(error),
                        "stage": "pit-collection",
                        "stages": (
                            error.stage_errors
                            if isinstance(error, PitCollectionStageError)
                            else {}
                        ),
                        "attempt": consecutive_failures,
                        "max_attempts": max_error_attempts,
                        "retries_exhausted": retries_exhausted,
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
                flush=True,
            )
            if report_exception is not None:
                try:
                    report_exception(error)
                except RuntimeError:
                    logger.exception("PIT collection exception alert could not be sent")
            if once:
                raise
            next_run_delay = seconds_until_next_run(now_fn())
            if retries_exhausted:
                logger.warning(
                    "PIT collector reached %d consecutive failures; "
                    "stopping retries until next scheduled run",
                    max_error_attempts,
                )
                consecutive_failures = 0
                sleep_fn(max(1.0, next_run_delay))
            elif next_run_delay <= error_retry_delay:
                consecutive_failures = 0
                sleep_fn(max(1.0, next_run_delay))
            else:
                sleep_fn(max(1.0, error_retry_delay))
