from __future__ import annotations

import html
import json
import logging
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from .calendar import MarketCalendarService, MarketSession
from .client import TossClient
from .config import Settings
from .cycle_funnel import REVIEW_PURPOSE, format_intraday_review_lines
from .models import Side, TradeSignal
from .paper import PaperLedgerStore, open_paper_ledger
from .risk import (
    ADVISOR_VETO_PREFIX,
    STICKY_VETO_MARKER,
    RiskContext,
    RiskLimits,
    RiskManager,
    UniverseCandidateRisk,
    UniverseRiskContext,
)
from .screening import format_market_scan_report

logger = logging.getLogger(__name__)

MARKET_SCAN_SYSTEM_PROMPT = (
    "너는 주식 초보에게 장전 상황을 쉽게 설명하는 setup-v2.3 한국 주식시장 "
    "분석가다. 제공된 JSON만 사용하고 전문용어는 바로 쉬운 말로 풀어라. "
    "RISK_OFF는 '시장 약세라 신규 진입에 주의', NEUTRAL은 '방향이 뚜렷하지 않음'으로 "
    "설명하라. 시장 레짐, 살펴본 종목 수, Rule 승인, Hermes 실험 후보, 하드 차단 사유, "
    "데이터 상태를 한국어 4~6문장과 700자 이내로 요약하라. 종목은 가능하면 종목명과 코드를 함께 "
    "표시하라. blockedReasons의 'missing:*'와 "
    "'missing:completed-daily-candles(n/200)'만 실제 필수 데이터 부족으로 설명하라. "
    "'violation:missing-price-setup'은 가격 데이터가 있지만 눌림 또는 과매도 반전 "
    "모양이 나오지 않은 정상 Rule 조건 탈락이다. Hermes는 missing-price-setup, "
    "rsi-chase, falling-knife를 참고 근거로 본다. PIT 수급 6세션은 필수지만 외국인 "
    "수급 반전은 v2.3에서 가점 신호이며 미반전만으로 탈락시키지 않는다. "
    "'violation:event-imminent'은 확인된 임박 이벤트 위험이며 Rule과 Hermes 모두 "
    "하드 차단이다. 이 세 사유를 데이터 누락 또는 미확인이라고 표현하지 마라. errors는 데이터 수집·평가 오류로 따로 "
    "설명하라. candidateSummary.ruleApproved와 hermesExperimental을 구분해 결론을 먼저 말하라. "
    "Rule 승인이 0이어도 hermesExperimental이 있으면 Hermes 관찰 후보는 있다고 말하라. "
    "둘 다 0개면 시스템 장애인지, 데이터 부족인지, 조건 미통과인지 "
    "구분해서 결론을 먼저 말하라. scanScope가 discovery-symbols이면 이 JSON은 고정 discovery "
    "목록이며 08:35 D-1 Rule 유니버스·Hermes Top30과 다를 수 있다. Hunter 눌림 재돌파는 "
    "장중 10:01~10:05이며 이 장전 JSON에 없다. MA 모멘텀 점수를 후보 근거로 만들지 말고, 직접적인 "
    "매수·매도 지시와 수익 보장은 하지 마라. 도구를 호출하지 마라."
)

HOURLY_WATCH_RUN_TYPE = "hourly_market_watch"
HOURLY_MARKET_MOVE = Decimal("0.02")
HOURLY_MARKET_DIVERGENCE = Decimal("0.03")
HOURLY_MISSED_MOVE = Decimal("0.03")
HOURLY_MISSED_RELATIVE_MOVE = Decimal("0.02")
HOURLY_PRIOR_REVIEW_LIMIT = 4
HOURLY_PRIOR_CONCLUSION_LIMIT = 700


class AutomationBusy(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PaperCycleNotice:
    severity: str
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class HermesAnalysis:
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True, slots=True)
class AutomationRunLog:
    run_type: str
    status: str
    stage: str
    started_at: datetime
    finished_at: datetime
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    error: str | None = None
    details: dict[str, object] | None = None


def paper_cycle_notice(job: dict[str, Any]) -> PaperCycleNotice | None:
    lines: list[str] = []
    severity = "info"
    exit_code = job.get("exitCode")
    if exit_code != 0:
        lines.append(f"cycle 종료 코드: {exit_code}")
        severity = "warning" if exit_code == 3 else "critical"

    cycle = job.get("cycle")
    if not isinstance(cycle, dict):
        lines.append("cycle 결과 JSON 누락")
        return PaperCycleNotice(severity="critical", lines=tuple(lines))
    if cycle.get("ok") is False:
        lines.append(f"cycle 실행 실패: {cycle.get('error', '원인 미상')}")
        severity = "critical"

    portfolios = cycle.get("portfolios")
    if isinstance(portfolios, dict):
        for portfolio_id, portfolio_cycle in portfolios.items():
            if not isinstance(portfolio_cycle, dict):
                continue
            nested = paper_cycle_notice(
                {
                    "exitCode": 0,
                    "cycle": portfolio_cycle,
                }
            )
            if nested is None:
                continue
            label = "규칙 기반" if portfolio_id == "rule" else "Hermes 개입"
            lines.extend(f"[{label}] {line}" for line in nested.lines)
            severity = _higher_severity(severity, nested.severity)

    summary = cycle.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    failed = _non_negative_int(summary.get("failed"))
    symbols = _non_negative_int(summary.get("symbols"))
    if failed:
        lines.append(f"종목 처리 실패: {failed}/{symbols or '?'}")
        severity = _higher_severity(severity, "warning")

    api_errors = _non_negative_int(cycle.get("consecutiveApiErrors"))
    if api_errors:
        lines.append(f"Toss API 오류 연속: {api_errors}회")
        target = "critical" if api_errors >= 5 else "warning"
        severity = _higher_severity(severity, target)

    daily_return = _decimal(cycle.get("dailyReturnRate"))
    if daily_return is not None and daily_return <= Decimal("-0.03"):
        lines.append(f"일일 손실 한도 도달: {daily_return:.2%}")
        severity = "critical"

    items = cycle.get("items")
    if isinstance(items, list):
        for raw_item in items:
            if not isinstance(raw_item, dict):
                continue
            symbol = str(raw_item.get("symbol") or "unknown")
            error = raw_item.get("error")
            if error:
                lines.append(f"{symbol} 오류: {str(error)[:500]}")
                severity = _higher_severity(severity, "warning")
            fill = raw_item.get("fill")
            if isinstance(fill, dict):
                side = str(fill.get("side") or "?")
                quantity = _grouped_number(fill.get("quantity"))
                price = _grouped_number(fill.get("price"))
                lines.append(f"paper 체결: {symbol} {side} {quantity} @ {price}")
            decision = raw_item.get("decision")
            if not isinstance(decision, dict) or decision.get("approved") is not False:
                continue
            violations = decision.get("violations")
            violations = violations if isinstance(violations, list) else []
            noteworthy = [
                str(violation)
                for violation in violations
                if violation not in {"duplicate-signal", "max-open-positions"}
                # The first veto is reported; its per-cycle carry-over is not.
                and not str(violation).startswith(
                    f"{ADVISOR_VETO_PREFIX}{STICKY_VETO_MARKER}"
                )
            ]
            if noteworthy:
                lines.append(f"{symbol} RiskManager 거부: {', '.join(noteworthy)}")
                target = (
                    "critical"
                    if {"daily-loss-limit", "api-error-kill-switch"} & set(noteworthy)
                    else "warning"
                )
                severity = _higher_severity(severity, target)

    review = cycle.get("intradayReview")
    if isinstance(review, dict):
        lines.extend(format_intraday_review_lines(review))

    if not lines:
        return None
    return PaperCycleNotice(severity=severity, lines=tuple(lines))


class DailyAutomation:
    def __init__(
        self,
        *,
        run_cycle: Callable[[], dict[str, Any]],
        analyze: Callable[[dict[str, Any]], str | HermesAnalysis],
        report: Callable[[dict[str, Any]], dict[str, Any]],
        report_notice: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        audit: Callable[[AutomationRunLog], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._run_cycle = run_cycle
        self._analyze = analyze
        self._report = report
        self._report_notice = report_notice
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()

    def run(self) -> dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            raise AutomationBusy("daily automation is already running")
        started_at = self._clock()
        usage = HermesAnalysis(content="")
        stage = "cycle"
        try:
            cycle = self._run_cycle()
            notice = paper_cycle_notice(cycle)
            notice_reported: dict[str, Any] | None = None
            notice_report_error: str | None = None
            if notice is not None and self._report_notice is not None:
                try:
                    notice_reported = self._report_notice(
                        {
                            "ok": True,
                            "cycle": cycle,
                            "analysis": "\n".join(notice.lines),
                            "severity": notice.severity,
                            "finishedAt": self._clock().isoformat(),
                        }
                    )
                except Exception as error:  # noqa: BLE001
                    notice_report_error = _safe_error(error)
                    logger.warning("paper cycle notice could not be sent")
            stage = "hermes"
            usage = _hermes_analysis(self._analyze(cycle))
            stage = "report"
            result = {
                "ok": True,
                "cycle": cycle,
                "analysis": usage.content,
                "hermesUsage": _hermes_usage(usage),
                "notices": list(notice.lines) if notice is not None else [],
                "finishedAt": self._clock().isoformat(),
            }
            if notice_reported is not None:
                result["noticeReported"] = notice_reported
            if notice_report_error is not None:
                result["noticeReportError"] = notice_report_error
            reported = self._report(result)
            result = {**result, "reported": reported}
            stage = "audit"
            audit_run_id = self._record_audit(
                status="succeeded",
                stage="completed",
                started_at=started_at,
                finished_at=self._clock(),
                usage=usage,
                details=_daily_run_details(cycle),
            )
            if audit_run_id is not None:
                result["auditRunId"] = audit_run_id
            return result
        except AutomationBusy:
            raise
        except Exception as error:
            failure = {
                "ok": False,
                "stage": stage,
                "error": _safe_error(error),
                "finishedAt": self._clock().isoformat(),
            }
            if stage != "audit":
                audit_run_id = self._record_failed_audit(
                    stage=stage,
                    started_at=started_at,
                    usage=usage,
                    error=failure["error"],
                )
                if audit_run_id is not None:
                    failure["auditRunId"] = audit_run_id
            if stage != "report":
                try:
                    self._report(failure)
                except Exception:  # noqa: BLE001
                    logger.warning("automation failure report could not be sent")
            raise RuntimeError(f"{stage} stage failed") from error
        finally:
            self._lock.release()

    def _record_audit(
        self,
        *,
        status: str,
        stage: str,
        started_at: datetime,
        finished_at: datetime,
        usage: HermesAnalysis,
        error: str | None = None,
        details: dict[str, object] | None = None,
    ) -> str | None:
        if self._audit is None:
            return None
        return self._audit(
            AutomationRunLog(
                run_type="daily",
                status=status,
                stage=stage,
                started_at=started_at,
                finished_at=finished_at,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
                error=error,
                details=details,
            )
        )

    def _record_failed_audit(
        self,
        *,
        stage: str,
        started_at: datetime,
        usage: HermesAnalysis,
        error: object,
    ) -> str | None:
        try:
            return self._record_audit(
                status="failed",
                stage=stage,
                started_at=started_at,
                finished_at=self._clock(),
                usage=usage,
                error=str(error),
            )
        except Exception:  # noqa: BLE001
            logger.error("daily automation audit could not be recorded")
            return None


class PaperCycleProcess:
    def __init__(
        self, *, interval: str | None = None, timeout_seconds: int = 600
    ) -> None:
        if interval not in {None, "1m", "1d"}:
            raise ValueError("paper cycle interval must be 1m or 1d")
        self._interval = interval
        self._timeout_seconds = timeout_seconds

    def run(self) -> dict[str, Any]:
        environment = dict(os.environ)
        environment["TRADING_ENABLED"] = "false"
        portfolios: dict[str, Any] = {}
        exit_code = 0
        for portfolio_id in ("rule", "hermes"):
            command = [
                sys.executable,
                "-m",
                "toss_trader",
                "run-paper-cycle",
                "--portfolio",
                portfolio_id,
            ]
            if portfolio_id == "hermes":
                command.append("--hermes-advisor")
                rule_cycle = portfolios.get("rule")
                rule_universe = (
                    rule_cycle.get("universe") if isinstance(rule_cycle, dict) else None
                )
                if isinstance(rule_universe, dict):
                    symbols = rule_universe.get("collectionSymbols") or rule_universe.get(
                        "symbols"
                    )
                    entry_symbols = rule_universe.get("entrySymbols")
                    run_id = rule_universe.get("runId")
                    if isinstance(symbols, list) and symbols:
                        command.extend(
                            ("--symbols", *(str(value) for value in symbols))
                        )
                    if isinstance(entry_symbols, list) and entry_symbols:
                        command.extend(
                            (
                                "--trend-entry-symbols",
                                *(str(value) for value in entry_symbols),
                            )
                        )
                    if run_id:
                        command.extend(("--trend-entry-key", str(run_id)))
            if self._interval is not None:
                command.extend(("--interval", self._interval))
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=self._timeout_seconds,
                env=environment,
                check=False,
            )
            output = completed.stdout.strip()
            error_output = completed.stderr.strip()
            payload = _load_json(output) if output else _load_json(error_output)
            if payload is None:
                payload = {
                    "ok": False,
                    "error": (
                        error_output or output or "paper cycle produced no output"
                    )[:4000],
                }
            portfolios[portfolio_id] = payload
            exit_code = max(exit_code, completed.returncode)
        return {
            "exitCode": exit_code,
            "cycle": {
                "comparison": True,
                "interval": self._interval or "1d",
                "portfolios": portfolios,
                "summary": {
                    "symbols": sum(
                        int(value.get("summary", {}).get("symbols", 0))
                        for value in portfolios.values()
                        if isinstance(value, dict)
                    ),
                    "signals": sum(
                        int(value.get("summary", {}).get("signals", 0))
                        for value in portfolios.values()
                        if isinstance(value, dict)
                    ),
                    "fills": sum(
                        int(value.get("summary", {}).get("fills", 0))
                        for value in portfolios.values()
                        if isinstance(value, dict)
                    ),
                    "skipped": sum(
                        int(value.get("summary", {}).get("skipped", 0))
                        for value in portfolios.values()
                        if isinstance(value, dict)
                    ),
                    "failed": sum(
                        int(value.get("summary", {}).get("failed", 0))
                        for value in portfolios.values()
                        if isinstance(value, dict)
                    ),
                },
            },
        }


class PaperPortfolioProcess:
    def __init__(self, *, timeout_seconds: int = 600) -> None:
        self._timeout_seconds = timeout_seconds

    def run(
        self,
        *,
        portfolio_id: str,
        interval: str,
        rule_cycle: dict[str, Any] | None = None,
        workflow_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if portfolio_id not in {"rule", "hermes"}:
            raise ValueError("workflow paper portfolio must be rule or hermes")
        if interval not in {"1m", "1d"}:
            raise ValueError("workflow paper interval must be 1m or 1d")
        command = [
            sys.executable,
            "-m",
            "toss_trader",
            "run-paper-cycle",
            "--portfolio",
            portfolio_id,
            "--interval",
            interval,
        ]
        snapshot_input: str | None = None
        if portfolio_id == "hermes":
            command.extend(("--hermes-advisor", "--snapshot-stdin"))
            snapshot_input = json.dumps(
                _rule_shared_snapshot(rule_cycle),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        environment = dict(os.environ)
        environment["TRADING_ENABLED"] = "false"
        context = workflow_context if isinstance(workflow_context, dict) else {}
        execution_id = context.get("executionId")
        if isinstance(execution_id, (str, int)):
            environment["N8N_PARENT_EXECUTION_ID"] = str(execution_id)
        environment["N8N_PARENT_WORKFLOW_ID"] = str(
            context.get("workflowId") or "unknown"
        )
        environment["PAPER_PORTFOLIO_ID"] = portfolio_id
        environment["PAPER_INTERVAL"] = interval
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            input=snapshot_input,
            timeout=self._timeout_seconds,
            env=environment,
            check=False,
        )
        raw = completed.stdout.strip() or completed.stderr.strip()
        payload = _load_json(raw)
        if payload is None:
            payload = {
                "ok": False,
                "error": (raw or "paper cycle produced no output")[:4000],
            }
        return {"exitCode": completed.returncode, "cycle": payload}


def _rule_shared_snapshot(rule_cycle: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(rule_cycle, dict):
        raise TypeError("Hermes paper task requires rule cycle JSON")
    cycle = rule_cycle.get("cycle")
    cycle = cycle if isinstance(cycle, dict) else rule_cycle
    snapshot = cycle.get("hermesSnapshot") or cycle.get("sharedSnapshot")
    if not isinstance(snapshot, dict):
        raise TypeError("rule cycle is missing shared market snapshot")
    if snapshot.get("version") != 1:
        raise ValueError("rule cycle snapshot version is unsupported")
    return snapshot


class IntradayPaperAutomation:
    def __init__(
        self,
        *,
        run_cycle: Callable[[], dict[str, Any]],
        report_notice: Callable[[dict[str, Any]], dict[str, Any]],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._run_cycle = run_cycle
        self._report_notice = report_notice
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()

    def run(self) -> dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            raise AutomationBusy("intraday paper cycle is already running")
        try:
            cycle = self._run_cycle()
            notice = paper_cycle_notice(cycle)
            result: dict[str, Any] = {
                "ok": cycle.get("exitCode") == 0,
                "cycle": cycle,
                "notices": list(notice.lines) if notice is not None else [],
                "finishedAt": self._clock().isoformat(),
            }
            if notice is not None:
                result["noticeReported"] = self._report_notice(
                    {
                        "ok": result["ok"],
                        "cycle": cycle,
                        "analysis": "\n".join(notice.lines),
                        "severity": notice.severity,
                        "finishedAt": result["finishedAt"],
                    }
                )
            return result
        except AutomationBusy:
            raise
        except Exception as error:
            try:
                self._report_notice(
                    {
                        "ok": False,
                        "stage": "intraday-cycle",
                        "error": _safe_error(error),
                        "finishedAt": self._clock().isoformat(),
                    }
                )
            except Exception:  # noqa: BLE001
                logger.warning("intraday paper cycle failure could not be reported")
            raise RuntimeError("intraday-cycle stage failed") from error
        finally:
            self._lock.release()


class MarketScanProcess:
    def __init__(self, *, timeout_seconds: int = 600) -> None:
        self._timeout_seconds = timeout_seconds

    def run(self) -> dict[str, Any]:
        environment = dict(os.environ)
        environment["TRADING_ENABLED"] = "false"
        completed = subprocess.run(
            [sys.executable, "-m", "toss_trader", "run-market-scan"],
            capture_output=True,
            text=True,
            timeout=self._timeout_seconds,
            env=environment,
            check=False,
        )
        output = completed.stdout.strip()
        error_output = completed.stderr.strip()
        payload = _load_json(output) if output else _load_json(error_output)
        if payload is None:
            payload = {
                "markets": [],
                "candidates": [],
                "errors": {"process": (error_output or output or "no output")[:4000]},
            }
        return {"exitCode": completed.returncode, "scan": payload}


class MarketScanAutomation:
    def __init__(
        self,
        *,
        run_scan: Callable[[], dict[str, Any]],
        analyze: Callable[[dict[str, Any]], str | HermesAnalysis],
        report: Callable[[dict[str, Any]], dict[str, Any]],
        audit: Callable[[AutomationRunLog], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._run_scan = run_scan
        self._analyze = analyze
        self._report = report
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()

    def run(self) -> dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            raise AutomationBusy("market scan automation is already running")
        started_at = self._clock()
        usage = HermesAnalysis(content="")
        stage = "scan"
        try:
            scan = self._run_scan()
            scan_payload = scan.get("scan")
            if not isinstance(scan_payload, dict):
                raise TypeError("market scan process returned invalid JSON")
            stage = "hermes"
            usage = _hermes_analysis(self._analyze(scan_payload))
            opinion = usage.content
            stage = "report"
            result = {
                "ok": True,
                "scan": scan,
                "opinion": opinion,
                "analysis": format_market_scan_report(scan, opinion=opinion),
                "hermesUsage": _hermes_usage(usage),
                "finishedAt": self._clock().isoformat(),
            }
            reported = self._report(result)
            result = {**result, "reported": reported}
            stage = "audit"
            audit_run_id = self._record_audit(
                status="succeeded",
                stage="completed",
                started_at=started_at,
                finished_at=self._clock(),
                usage=usage,
                details=_market_run_details(scan),
            )
            if audit_run_id is not None:
                result["auditRunId"] = audit_run_id
            return result
        except AutomationBusy:
            raise
        except Exception as error:
            failure = {
                "ok": False,
                "stage": stage,
                "error": _safe_error(error),
                "finishedAt": self._clock().isoformat(),
            }
            if stage != "audit":
                audit_run_id = self._record_failed_audit(
                    stage=stage,
                    started_at=started_at,
                    usage=usage,
                    error=failure["error"],
                )
                if audit_run_id is not None:
                    failure["auditRunId"] = audit_run_id
            if stage != "report":
                try:
                    self._report(failure)
                except Exception:  # noqa: BLE001
                    logger.warning("market scan failure report could not be sent")
            raise RuntimeError(f"{stage} stage failed") from error
        finally:
            self._lock.release()

    def _record_audit(
        self,
        *,
        status: str,
        stage: str,
        started_at: datetime,
        finished_at: datetime,
        usage: HermesAnalysis,
        error: str | None = None,
        details: dict[str, object] | None = None,
    ) -> str | None:
        if self._audit is None:
            return None
        return self._audit(
            AutomationRunLog(
                run_type="market_scan",
                status=status,
                stage=stage,
                started_at=started_at,
                finished_at=finished_at,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
                error=error,
                details=details,
            )
        )

    def _record_failed_audit(
        self,
        *,
        stage: str,
        started_at: datetime,
        usage: HermesAnalysis,
        error: object,
    ) -> str | None:
        try:
            return self._record_audit(
                status="failed",
                stage=stage,
                started_at=started_at,
                finished_at=self._clock(),
                usage=usage,
                error=str(error),
            )
        except Exception:  # noqa: BLE001
            logger.error("market scan automation audit could not be recorded")
            return None


class HermesAnalyzer:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "http://hermes:8642",
        timeout_seconds: int = 300,
        system_prompt: str | None = None,
    ) -> None:
        if len(api_key) < 16:
            raise ValueError("HERMES_API_KEY must contain at least 16 characters")
        self._api_key = api_key
        self._url = f"{base_url.rstrip('/')}/v1/chat/completions"
        self._timeout_seconds = timeout_seconds
        self._system_prompt = system_prompt or (
            "너는 Toss Trader paper trading 운영 분석기다. "
            "제공된 JSON만 분석하고 도구를 호출하지 마라. "
            "한국어 평문 6줄 이내로 결과, 신호, 체결, 실패, "
            "수익률, 다음 확인사항을 요약하라. 매매 추천은 하지 마라."
        )

    def analyze(self, cycle: dict[str, Any]) -> HermesAnalysis:
        cycle_json = json.dumps(cycle, ensure_ascii=False, default=str)
        request_body = {
            "model": "hermes-agent",
            "stream": False,
            "messages": [
                {
                    "role": "system",
                    "content": self._system_prompt,
                },
                {"role": "user", "content": cycle_json[:65_536]},
            ],
        }
        request = urllib.request.Request(
            self._url,
            data=json.dumps(request_body, ensure_ascii=False).encode(),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._timeout_seconds
            ) as response:
                payload = json.loads(response.read())
        except (OSError, urllib.error.HTTPError, json.JSONDecodeError) as error:
            raise RuntimeError("Hermes API request failed") from error
        return _hermes_analysis_from_response(payload)


class AlertmanagerReporter:
    def __init__(
        self,
        *,
        url: str = "http://alertmanager:9093/api/v2/alerts",
        timeout_seconds: int = 10,
        clock: Callable[[], datetime] | None = None,
        alert_name: str = "TossTraderDailyReport",
        summary: str = "Toss Trader paper daily report",
    ) -> None:
        self._url = url
        self._timeout_seconds = timeout_seconds
        self._clock = clock or (lambda: datetime.now(UTC))
        self._alert_name = alert_name
        self._summary = summary

    def report(self, result: dict[str, Any]) -> dict[str, Any]:
        now = self._clock()
        ok = bool(result.get("ok"))
        job = result.get("cycle") or result.get("scan")
        job = job if isinstance(job, dict) else {}
        exit_code = job.get("exitCode")
        severity = "info" if ok and exit_code == 0 else "warning"
        if not ok:
            severity = "critical"
        requested_severity = result.get("severity")
        if requested_severity in {"info", "warning", "critical"}:
            severity = str(requested_severity)
        analysis = result.get("analysis")
        if ok:
            description = str(result.get("analysis", ""))
        elif isinstance(analysis, str) and analysis.strip():
            description = analysis
        elif result.get("stage") == "hermes":
            description = f"Hermes 분석 실패\n{result.get('error', 'failed')}"
        else:
            description = (
                f"{result.get('stage', 'unknown')}: {result.get('error', 'failed')}"
            )
        alert = [
            {
                "labels": {
                    "alertname": self._alert_name,
                    "severity": severity,
                    "service": "toss-trader",
                },
                "annotations": {
                    "summary": self._summary,
                    "description": html.escape(description[:4000]),
                },
                "startsAt": _utc_iso(now),
                "endsAt": _utc_iso(now + timedelta(minutes=2)),
                "generatorURL": "http://prometheus:9090",
            }
        ]
        request = urllib.request.Request(
            self._url,
            data=json.dumps(alert, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._timeout_seconds
            ) as response:
                response.read()
        except (OSError, urllib.error.HTTPError) as error:
            raise RuntimeError("Alertmanager report failed") from error
        return {"accepted": True, "severity": severity}


def create_daily_automation_from_env() -> DailyAutomation:
    from .llm import build_analyzer_from_env

    api_key = os.environ.get("HERMES_API_KEY", "")
    alertmanager_url = os.environ.get(
        "ALERTMANAGER_API_URL",
        "http://alertmanager:9093/api/v2/alerts",
    )
    analyzer = build_analyzer_from_env(
        system_prompt=(
            "너는 Toss Trader paper trading 운영 분석기다. "
            "제공된 JSON만 분석하고 도구를 호출하지 마라. "
            "한국어 평문 6줄 이내로 결과, 신호, 체결, 실패, "
            "수익률, 다음 확인사항을 요약하라. 매매 추천은 하지 마라."
        ),
        prefer_fast=True,
        hermes_api_key=api_key,
        hermes_base_url=os.environ.get(
            "HERMES_API_BASE_URL", "http://hermes-analysis:8642"
        ),
    )
    return DailyAutomation(
        run_cycle=PaperCycleProcess().run,
        analyze=analyzer.analyze,
        report=AlertmanagerReporter(
            url=alertmanager_url,
        ).report,
        report_notice=AlertmanagerReporter(
            url=alertmanager_url,
            alert_name="TossTraderPaperCycleNotice",
            summary="Toss Trader paper cycle 특이사항",
        ).report,
        audit=_record_automation_run_from_env,
    )


def create_intraday_paper_automation_from_env() -> IntradayPaperAutomation:
    return IntradayPaperAutomation(
        run_cycle=PaperCycleProcess(interval="1m").run,
        report_notice=AlertmanagerReporter(
            url=os.environ.get(
                "ALERTMANAGER_API_URL",
                "http://alertmanager:9093/api/v2/alerts",
            ),
            alert_name="TossTraderPaperCycleNotice",
            summary="Toss Trader 장중 paper cycle 특이사항",
        ).report,
    )


def create_market_scan_automation_from_env() -> MarketScanAutomation:
    from .llm import build_analyzer_from_env

    api_key = os.environ.get("HERMES_API_KEY", "")
    analyzer = build_analyzer_from_env(
        system_prompt=MARKET_SCAN_SYSTEM_PROMPT,
        prefer_fast=True,
        hermes_api_key=api_key,
        hermes_base_url=os.environ.get(
            "HERMES_API_BASE_URL", "http://hermes-analysis:8642"
        ),
    )
    return MarketScanAutomation(
        run_scan=MarketScanProcess().run,
        analyze=analyzer.analyze,
        report=AlertmanagerReporter(
            url=os.environ.get(
                "ALERTMANAGER_API_URL",
                "http://alertmanager:9093/api/v2/alerts",
            ),
            alert_name="TossTraderMarketScan",
            summary="Toss Trader 시장분석·종목발굴",
        ).report,
        audit=_record_automation_run_from_env,
    )


class WorkflowTaskService:
    def __init__(
        self,
        *,
        paper: PaperPortfolioProcess,
        market_scan: MarketScanProcess,
        market_analyzer: HermesAnalyzer,
        daily_analyzer: HermesAnalyzer,
        market_reporter: AlertmanagerReporter,
        paper_reporter: AlertmanagerReporter,
        daily_reporter: AlertmanagerReporter,
        failure_reporter: AlertmanagerReporter,
        hourly_reporter: AlertmanagerReporter | None = None,
        panel_ledger: Callable[[], PaperLedgerStore] | None = None,
        audit: Callable[[AutomationRunLog], str] | None = None,
        market_session: Callable[[datetime], MarketSession] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._paper = paper
        self._market_scan = market_scan
        self._market_analyzer = market_analyzer
        self._daily_analyzer = daily_analyzer
        self._market_reporter = market_reporter
        self._paper_reporter = paper_reporter
        self._daily_reporter = daily_reporter
        self._failure_reporter = failure_reporter
        self._hourly_reporter = hourly_reporter or daily_reporter
        self._panel_ledger = panel_ledger
        self._audit = audit
        self._market_session = market_session
        self._clock = clock or (lambda: datetime.now(UTC))

    def run(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        started_at = self._clock()
        try:
            result = self._dispatch(path, payload)
        except Exception as error:
            self._audit_flow(path, payload, started_at, error=error)
            raise
        if path not in {"/workflow/daily-panel-claim", "/workflow/daily-panel-llm"}:
            self._audit_flow(path, payload, started_at, result=result)
        return result

    def _dispatch(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/workflow/market-session":
            if self._market_session is None:
                raise RuntimeError("Toss market calendar is not configured")
            return _market_session_payload(self._market_session(self._clock()))
        if path == "/workflow/market-scan":
            return self._market_scan.run()
        if path == "/workflow/paper-rule-1m":
            return self._paper.run(
                portfolio_id="rule",
                interval="1m",
                workflow_context=payload.get("_workflow"),
            )
        if path == "/workflow/paper-rule-1d":
            return self._paper.run(
                portfolio_id="rule",
                interval="1d",
                workflow_context=payload.get("_workflow"),
            )
        if path == "/workflow/paper-hermes-1m":
            return self._paper.run(
                portfolio_id="hermes",
                interval="1m",
                rule_cycle=payload.get("rule"),
                workflow_context=payload.get("_workflow"),
            )
        if path == "/workflow/paper-hermes-1d":
            return self._paper.run(
                portfolio_id="hermes",
                interval="1d",
                rule_cycle=payload.get("rule"),
                workflow_context=payload.get("_workflow"),
            )
        if path == "/workflow/hermes-market":
            return self._analyze_market(payload)
        if path == "/workflow/hermes-daily":
            return self._analyze_daily(payload)
        if path == "/workflow/hermes-market-result":
            return self._complete_market(payload)
        if path == "/workflow/hermes-daily-result":
            return self._complete_daily(payload)
        if path == "/workflow/daily-panel-enqueue":
            return self._enqueue_daily_panel(payload)
        if path == "/workflow/hourly-panel-enqueue":
            return self._enqueue_hourly_panel(payload)
        if path == "/workflow/daily-panel-claim":
            return self._claim_daily_panel()
        if path == "/workflow/daily-panel-llm":
            return self._complete_daily_panel_llm(payload)
        if path == "/workflow/daily-panel-opinion":
            return self._record_daily_panel_opinion(payload)
        if path == "/workflow/daily-panel-complete":
            return self._complete_daily_panel(payload)
        if path == "/workflow/hourly-panel-complete":
            return self._complete_hourly_panel(payload)
        if path == "/workflow/daily-panel-fail":
            return self._fail_daily_panel(payload)
        if path == "/workflow/hourly-panel-fail":
            return self._fail_hourly_panel(payload)
        if path == "/workflow/report-market":
            return self._market_reporter.report(_required_result(payload))
        if path == "/workflow/report-paper":
            return self._report_paper(payload)
        if path == "/workflow/report-daily":
            return self._daily_reporter.report(_required_result(payload))
        if path == "/workflow/report-failure":
            failure = _workflow_failure(payload)
            return self._failure_reporter.report(
                {
                    "ok": False,
                    "stage": "n8n-workflow",
                    "analysis": failure["message"],
                    "severity": failure["severity"],
                }
            )
        if path == "/workflow/risk-manager-evaluate":
            return _evaluate_risk_payload(payload)
        if path == "/workflow/risk-manager-audit":
            return _risk_audit_payload(payload)
        raise ValueError("unknown workflow task")

    def _audit_flow(
        self,
        path: str,
        payload: dict[str, Any],
        started_at: datetime,
        *,
        result: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        if self._audit is None:
            return
        context = payload.get("_workflow")
        context = context if isinstance(context, dict) else {}
        finished_at = self._clock()
        status = "failed" if error is not None else _flow_status(context, result)
        usage = _flow_usage(result)
        self._audit(
            AutomationRunLog(
                run_type="n8n_flow",
                status=status,
                stage=str(context.get("stage") or path.removeprefix("/workflow/")),
                started_at=started_at,
                finished_at=finished_at,
                prompt_tokens=usage[0],
                completion_tokens=usage[1],
                total_tokens=usage[2],
                error=_safe_error(error) if error is not None else None,
                details=_flow_audit_details(path, context, payload, result),
            )
        )

    def _analyze_market(self, payload: dict[str, Any]) -> dict[str, Any]:
        scan = payload.get("scan")
        scan = scan.get("scan") if isinstance(scan, dict) else None
        if not isinstance(scan, dict):
            raise TypeError("market workflow is missing scan JSON")
        started_at = self._clock()
        try:
            usage = self._market_analyzer.analyze(scan)
        except Exception as error:
            self._audit_failure("market_scan", started_at, error)
            raise
        result = {
            "ok": True,
            "scan": payload["scan"],
            "opinion": usage.content,
            "analysis": format_market_scan_report(
                payload["scan"], opinion=usage.content
            ),
            "hermesUsage": _hermes_usage(usage),
            "finishedAt": self._clock().isoformat(),
        }
        self._audit_usage("market_scan", started_at, usage, result)
        return result

    def _analyze_daily(self, payload: dict[str, Any]) -> dict[str, Any]:
        comparison = _comparison_payload(payload)
        started_at = self._clock()
        try:
            usage = self._daily_analyzer.analyze(comparison)
        except Exception as error:
            self._audit_failure("daily", started_at, error)
            raise
        result = {
            "ok": True,
            "cycle": comparison,
            "analysis": usage.content,
            "hermesUsage": _hermes_usage(usage),
            "finishedAt": self._clock().isoformat(),
        }
        self._audit_usage("daily", started_at, usage, result)
        return result

    def _complete_market(self, payload: dict[str, Any]) -> dict[str, Any]:
        scan = payload.get("scan")
        if not isinstance(scan, dict) or not isinstance(scan.get("scan"), dict):
            raise TypeError("market workflow is missing scan JSON")
        started_at = self._clock()
        try:
            usage = _hermes_analysis_from_response(payload.get("hermesResponse"))
        except Exception as error:
            self._audit_failure("market_scan", started_at, error)
            raise
        result = {
            "ok": True,
            "scan": scan,
            "opinion": usage.content,
            "analysis": format_market_scan_report(scan, opinion=usage.content),
            "hermesUsage": _hermes_usage(usage),
            "finishedAt": self._clock().isoformat(),
        }
        self._audit_usage("market_scan", started_at, usage, result)
        return result

    def _complete_daily(self, payload: dict[str, Any]) -> dict[str, Any]:
        comparison = _comparison_payload(payload)
        started_at = self._clock()
        try:
            usage = _hermes_analysis_from_response(payload.get("hermesResponse"))
        except Exception as error:
            self._audit_failure("daily", started_at, error)
            raise
        result = {
            "ok": True,
            "cycle": comparison,
            "analysis": usage.content,
            "hermesUsage": _hermes_usage(usage),
            "finishedAt": self._clock().isoformat(),
        }
        self._audit_usage("daily", started_at, usage, result)
        return result

    def _enqueue_daily_panel(self, payload: dict[str, Any]) -> dict[str, Any]:
        context = _comparison_payload(payload)
        workflow = payload.get("_workflow")
        workflow = workflow if isinstance(workflow, dict) else {}
        execution_id = _required_panel_text(workflow.get("executionId"), "executionId")
        panel_id = str(uuid4())
        ledger = self._required_panel_ledger()
        try:
            panel_id = ledger.enqueue_daily_panel(
                panel_id=panel_id,
                execution_id=execution_id,
                context=context,
                queued_at=self._clock(),
            )
        finally:
            ledger.close()
        return {"ok": True, "queued": True, "panelId": panel_id}

    def _enqueue_hourly_panel(self, payload: dict[str, Any]) -> dict[str, Any]:
        context = _hourly_market_payload(payload)
        watch = context["cycle"]["hourlyWatchV1"]
        anomalies = watch["anomalies"]
        fingerprint = str(watch["fingerprint"])
        business_date = str(watch["businessDate"])
        workflow = payload.get("_workflow")
        workflow = workflow if isinstance(workflow, dict) else {}
        execution_id = _required_panel_text(workflow.get("executionId"), "executionId")
        ledger = self._required_panel_ledger()
        panel_id: str | None = None
        try:
            watch["priorHourlyReviewsV1"] = _prior_hourly_reviews(
                ledger,
                business_date=business_date,
                observed_at=_required_aware_timestamp(
                    watch["observedAt"], "hourlyWatchV1.observedAt"
                ),
            )
            previous = _latest_hourly_fingerprint(ledger, business_date)
            if anomalies and previous != fingerprint:
                panel_id = ledger.enqueue_daily_panel(
                    panel_id=str(uuid4()),
                    execution_id=execution_id,
                    context=context,
                    queued_at=self._clock(),
                )
        finally:
            ledger.close()
        reason = (
            "queued"
            if panel_id is not None
            else "no-anomaly"
            if not anomalies
            else "unchanged-anomaly"
        )
        self._record_hourly_watch(
            context=context,
            status=reason,
            queued=panel_id is not None,
        )
        result: dict[str, Any] = {
            "ok": True,
            "queued": panel_id is not None,
            "reason": reason,
            "anomalyCount": len(anomalies),
            "fingerprint": fingerprint,
        }
        if panel_id is not None:
            result["panelId"] = panel_id
        return result

    def _claim_daily_panel(self) -> dict[str, Any]:
        now = self._clock()
        ledger = self._required_panel_ledger()
        try:
            panel = ledger.claim_daily_panel(
                claimed_at=now,
                stale_before=now - timedelta(minutes=30),
            )
        finally:
            ledger.close()
        if panel is None:
            return {"ok": True, "claimed": False}
        return {"ok": True, "claimed": True, **panel}

    def _complete_daily_panel(self, payload: dict[str, Any]) -> dict[str, Any]:
        panel_id = _required_panel_text(payload.get("panelId"), "panelId")
        opinions = _daily_panel_opinions(payload.get("opinions"))
        judge = next(item for item in opinions if item["stage"] == "judge:hermes")
        ledger = self._required_panel_ledger()
        try:
            for opinion in opinions:
                ledger.record_daily_panel_opinion(panel_id=panel_id, **opinion)
            analysis_text = _append_daily_panel_footer(
                str(judge["content"]),
                panel_id=panel_id,
                ledger=ledger,
                now=self._clock(),
            )
            report = self._daily_reporter.report(
                {
                    "ok": True,
                    "cycle": {"exitCode": 0},
                    "analysis": analysis_text,
                }
            )
            ledger.finish_daily_panel(
                panel_id=panel_id,
                status="succeeded",
                finished_at=self._clock(),
            )
        finally:
            ledger.close()
        return {"ok": True, "panelId": panel_id, "reported": report}

    def _complete_hourly_panel(self, payload: dict[str, Any]) -> dict[str, Any]:
        panel_id = _required_panel_text(payload.get("panelId"), "panelId")
        opinion = _daily_panel_opinion(payload.get("opinion"))
        if opinion["stage"] != "judge:hermes":
            raise ValueError("hourly panel requires judge:hermes")
        ledger = self._required_panel_ledger()
        try:
            ledger.record_daily_panel_opinion(panel_id=panel_id, **opinion)
            report = self._hourly_reporter.report(
                {
                    "ok": True,
                    "cycle": {"exitCode": 0},
                    "analysis": opinion["content"],
                    "severity": "warning",
                }
            )
            ledger.finish_daily_panel(
                panel_id=panel_id,
                status="succeeded",
                finished_at=self._clock(),
            )
        finally:
            ledger.close()
        return {"ok": True, "panelId": panel_id, "reported": report}

    def _record_daily_panel_opinion(
        self, payload: dict[str, Any]
    ) -> dict[str, Any]:
        panel_id = _required_panel_text(payload.get("panelId"), "panelId")
        opinion = _daily_panel_opinion(payload.get("opinion"))
        ledger = self._required_panel_ledger()
        try:
            ledger.record_daily_panel_opinion(panel_id=panel_id, **opinion)
        finally:
            ledger.close()
        return {"ok": True, "panelId": panel_id, "stage": opinion["stage"]}

    def _fail_daily_panel(self, payload: dict[str, Any]) -> dict[str, Any]:
        panel_id = _required_panel_text(payload.get("panelId"), "panelId")
        error = _required_panel_text(payload.get("error"), "error")[:1000]
        ledger = self._required_panel_ledger()
        try:
            ledger.finish_daily_panel(
                panel_id=panel_id,
                status="failed",
                finished_at=self._clock(),
                error=error,
            )
        finally:
            ledger.close()
        reported = self._failure_reporter.report(
            {
                "ok": False,
                "stage": "daily-panel",
                "error": error,
                "analysis": f"마감 다중 분석 실패\n{error}",
                "severity": "critical",
            }
        )
        return {"ok": False, "panelId": panel_id, "reported": reported}

    def _fail_hourly_panel(self, payload: dict[str, Any]) -> dict[str, Any]:
        panel_id = _required_panel_text(payload.get("panelId"), "panelId")
        error = _required_panel_text(payload.get("error"), "error")[:1000]
        ledger = self._required_panel_ledger()
        try:
            ledger.finish_daily_panel(
                panel_id=panel_id,
                status="failed",
                finished_at=self._clock(),
                error=error,
            )
        finally:
            ledger.close()
        reported = self._failure_reporter.report(
            {
                "ok": False,
                "stage": "hourly-market-watch",
                "error": error,
                "analysis": f"시간별 시장 감시 실패\n{error}",
                "severity": "critical",
            }
        )
        return {"ok": False, "panelId": panel_id, "reported": reported}

    def _complete_daily_panel_llm(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .llm import (
            DEFAULT_ANTHROPIC_MODEL,
            DEFAULT_GEMINI_MODEL,
            AnthropicAnalyzer,
            GeminiAnalyzer,
        )

        provider = _required_panel_text(payload.get("provider"), "provider").lower()
        if provider not in {"anthropic", "gemini"}:
            raise ValueError("provider must be anthropic or gemini")
        prompt = _required_panel_text(payload.get("prompt"), "prompt")
        role = _required_panel_text(payload.get("role"), "role")[:120]
        raw_model = str(payload.get("model") or "").strip()
        if not raw_model:
            raw_model = (
                DEFAULT_ANTHROPIC_MODEL
                if provider == "anthropic"
                else DEFAULT_GEMINI_MODEL
            )
        if not re.fullmatch(r"[A-Za-z0-9._-]{2,80}", raw_model):
            raise ValueError("model contains unsupported characters")
        raw_max_tokens = payload.get("maxTokens", 8192)
        if isinstance(raw_max_tokens, bool) or not isinstance(raw_max_tokens, int):
            raise TypeError("maxTokens must be an integer")
        max_tokens = max(64, min(raw_max_tokens, 16384))
        raw_limit = payload.get("contentLimit", 5000)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise TypeError("contentLimit must be an integer")
        content_limit = max(200, min(raw_limit, 8000))
        system_prompt = (
            "You are a disciplined Korean equity paper-trading analyst. "
            "Follow the user prompt concisely and use only the supplied facts."
        )
        started_at = self._clock()
        if provider == "anthropic":
            api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
            if len(api_key) < 16:
                raise RuntimeError("ANTHROPIC_API_KEY is not configured")
            client = AnthropicAnalyzer(
                api_key=api_key,
                model=raw_model,
                system_prompt=system_prompt,
                timeout_seconds=120,
                max_tokens=max_tokens,
            )
        else:
            api_key = os.environ.get("GEMINI_API_KEY", "").strip()
            if len(api_key) < 16:
                raise RuntimeError("GEMINI_API_KEY is not configured")
            client = GeminiAnalyzer(
                api_key=api_key,
                model=raw_model,
                system_prompt=system_prompt,
                timeout_seconds=120,
                max_tokens=max_tokens,
                thinking_level="low",
            )
        llm_result = client.complete(prompt)
        finished_at = self._clock()
        content = llm_result.content.strip()[:content_limit]
        if not content:
            raise RuntimeError(f"{provider} panel response was empty")
        total_tokens = max(
            llm_result.total_tokens,
            llm_result.prompt_tokens + llm_result.completion_tokens,
        )
        return {
            "role": role,
            "provider": provider,
            "model": llm_result.model or raw_model,
            "content": content,
            "startedAt": started_at.isoformat(),
            "finishedAt": finished_at.isoformat(),
            "promptTokens": llm_result.prompt_tokens,
            "completionTokens": llm_result.completion_tokens,
            "totalTokens": total_tokens,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
        }

    def _record_hourly_watch(
        self,
        *,
        context: dict[str, Any],
        status: str,
        queued: bool,
    ) -> None:
        if self._audit is None:
            return
        watch = context["cycle"]["hourlyWatchV1"]
        self._audit(
            AutomationRunLog(
                run_type=HOURLY_WATCH_RUN_TYPE,
                status="succeeded",
                stage=status,
                started_at=self._clock(),
                finished_at=self._clock(),
                details={
                    "businessDate": watch["businessDate"],
                    "observedAt": watch["observedAt"],
                    "fingerprint": watch["fingerprint"],
                    "anomalyCount": len(watch["anomalies"]),
                    "anomalyKinds": sorted(
                        {str(item["kind"]) for item in watch["anomalies"]}
                    ),
                    "queued": queued,
                    "assistant": _hourly_watch_summary(watch, status=status),
                },
            )
        )

    def _required_panel_ledger(self) -> PaperLedgerStore:
        if self._panel_ledger is None:
            raise RuntimeError("daily panel ledger is not configured")
        return self._panel_ledger()

    def _report_paper(self, payload: dict[str, Any]) -> dict[str, Any]:
        comparison = _comparison_payload(payload)
        notice = paper_cycle_notice(comparison)
        if notice is None:
            return {"accepted": False, "skipped": True, "reason": "no-notice"}
        return self._paper_reporter.report(
            {
                "ok": comparison.get("exitCode") == 0,
                "cycle": comparison,
                "analysis": "\n".join(notice.lines),
                "severity": notice.severity,
            }
        )

    def _audit_usage(
        self,
        run_type: str,
        started_at: datetime,
        usage: HermesAnalysis,
        result: dict[str, Any],
    ) -> None:
        if self._audit is None:
            return
        self._audit(
            AutomationRunLog(
                run_type=run_type,
                status="succeeded",
                stage="completed",
                started_at=started_at,
                finished_at=self._clock(),
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
                details={
                    "orchestrator": "n8n",
                    "ok": bool(result.get("ok")),
                    "assistant": usage.content,
                },
            )
        )

    def _audit_failure(
        self, run_type: str, started_at: datetime, error: Exception
    ) -> None:
        if self._audit is None:
            return
        self._audit(
            AutomationRunLog(
                run_type=run_type,
                status="failed",
                stage="hermes",
                started_at=started_at,
                finished_at=self._clock(),
                error=_safe_error(error),
                details={"orchestrator": "n8n"},
            )
        )


def create_workflow_task_service_from_env() -> WorkflowTaskService:
    from .llm import build_analyzer_from_env

    api_key = os.environ.get("HERMES_API_KEY", "")
    base_url = os.environ.get("HERMES_API_BASE_URL", "http://hermes-analysis:8642")
    alertmanager_url = os.environ.get(
        "ALERTMANAGER_API_URL", "http://alertmanager:9093/api/v2/alerts"
    )
    market_analyzer = build_analyzer_from_env(
        system_prompt=MARKET_SCAN_SYSTEM_PROMPT,
        prefer_fast=True,
        hermes_api_key=api_key,
        hermes_base_url=base_url,
    )
    daily_analyzer = build_analyzer_from_env(
        system_prompt=(
            "너는 Toss Trader paper trading 운영 분석기다. "
            "제공된 JSON만 분석하고 도구를 호출하지 마라. "
            "한국어 평문 6줄 이내로 결과, 신호, 체결, 실패, "
            "수익률, 다음 확인사항을 요약하라. 매매 추천은 하지 마라."
        ),
        prefer_fast=True,
        hermes_api_key=api_key,
        hermes_base_url=base_url,
    )
    return WorkflowTaskService(
        paper=PaperPortfolioProcess(),
        market_scan=MarketScanProcess(),
        market_analyzer=market_analyzer,  # type: ignore[arg-type]
        daily_analyzer=daily_analyzer,  # type: ignore[arg-type]
        market_reporter=AlertmanagerReporter(
            url=alertmanager_url,
            alert_name="TossTraderMarketScan",
            summary="Toss Trader 시장분석·종목발굴",
        ),
        paper_reporter=AlertmanagerReporter(
            url=alertmanager_url,
            alert_name="TossTraderPaperCycleNotice",
            summary="Toss Trader 장중 paper cycle 특이사항",
        ),
        daily_reporter=AlertmanagerReporter(url=alertmanager_url),
        hourly_reporter=AlertmanagerReporter(
            url=alertmanager_url,
            alert_name="TossTraderHourlyMarketWatch",
            summary="Toss Trader 시간별 시장 감시 특이사항",
        ),
        failure_reporter=AlertmanagerReporter(
            url=alertmanager_url,
            alert_name="TossTraderWorkflowFailure",
            summary="Toss Trader n8n workflow 실패",
        ),
        panel_ledger=_open_panel_ledger_from_env,
        audit=_record_automation_run_from_env,
        market_session=_market_session_lookup_from_env(),
    )


def _market_session_lookup_from_env() -> Callable[[datetime], MarketSession]:
    settings = Settings.from_env()
    client_id, client_secret = settings.require_credentials()
    calendar = MarketCalendarService(
        TossClient(
            client_id=client_id,
            client_secret=client_secret,
            account_seq=settings.account_seq,
            base_url=settings.base_url,
            candle_min_interval_seconds=settings.candle_request_interval_seconds,
        )
    )
    return lambda now: calendar.regular_session("KR", now=now)


def _market_session_payload(session: MarketSession) -> dict[str, object]:
    return {
        "ok": True,
        "country": session.country,
        "businessDate": session.business_date.isoformat(),
        "isBusinessDay": session.is_business_day,
        "marketOpenAt": (
            session.market_open_at.isoformat()
            if session.market_open_at is not None
            else None
        ),
        "marketCloseAt": (
            session.market_close_at.isoformat()
            if session.market_close_at is not None
            else None
        ),
    }


def _comparison_payload(payload: dict[str, Any]) -> dict[str, Any]:
    rule = payload.get("rule")
    hermes = payload.get("hermes")
    if not isinstance(rule, dict) or not isinstance(hermes, dict):
        raise TypeError("comparison workflow requires rule and hermes JSON")
    briefing_kind = payload.get("briefingKind", "close")
    if briefing_kind not in {"midday", "close"}:
        raise ValueError("briefingKind must be midday or close")
    briefing_observed_at = payload.get("briefingObservedAt")
    if briefing_observed_at is not None and not isinstance(
        briefing_observed_at, str
    ):
        raise TypeError("briefingObservedAt must be text")
    if briefing_observed_at is not None:
        observed_at = datetime.fromisoformat(briefing_observed_at)
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("briefingObservedAt must include a timezone offset")
        seoul = observed_at.astimezone(ZoneInfo("Asia/Seoul"))
        if 11 <= seoul.hour < 15 and briefing_kind != "midday":
            raise ValueError("midday briefingKind does not match observed time")
        if briefing_kind == "midday" and not 11 <= seoul.hour < 15:
            raise ValueError("midday briefingKind does not match observed time")
    portfolios = {
        "rule": _compact_panel_cycle(rule.get("cycle", rule)),
        "hermes": _compact_panel_cycle(hermes.get("cycle", hermes)),
    }
    market_context = _panel_market_context(
        rule.get("cycle", rule), hermes.get("cycle", hermes)
    )
    summaries = [
        value.get("summary", {})
        for value in portfolios.values()
        if isinstance(value, dict)
    ]
    snapshot = {
        "schemaVersion": 2,
        "kind": briefing_kind,
        "observedAt": briefing_observed_at,
        "portfolios": portfolios,
    }
    if market_context is not None:
        snapshot["marketContext"] = market_context
    return {
        "exitCode": max(int(rule.get("exitCode", 1)), int(hermes.get("exitCode", 1))),
        "briefing": {
            "kind": briefing_kind,
            "observedAt": briefing_observed_at,
            "isFinal": briefing_kind == "close",
        },
        "cycle": {
            "comparison": True,
            "middaySnapshotV2": snapshot,
            "dailyReview": {"purpose": REVIEW_PURPOSE, "schemaVersion": 2},
            "summary": {
                key: sum(int(summary.get(key, 0)) for summary in summaries)
                for key in ("symbols", "signals", "fills", "skipped", "failed")
            },
        },
    }


def _hourly_market_payload(payload: dict[str, Any]) -> dict[str, Any]:
    rule = payload.get("rule")
    hermes = payload.get("hermes")
    if not isinstance(rule, dict) or not isinstance(hermes, dict):
        raise TypeError("hourly market workflow requires rule and hermes JSON")
    observed_at = _required_aware_timestamp(payload.get("observedAt"), "observedAt")
    local = observed_at.astimezone(ZoneInfo("Asia/Seoul"))
    cycles = {
        "rule": _workflow_cycle(rule),
        "hermes": _workflow_cycle(hermes),
    }
    market_context = _hourly_market_context(*cycles.values())
    market_rows = tuple(
        item
        for key in ("benchmarks", "symbols")
        for item in market_context.get(key, ())
        if isinstance(item, dict)
    )
    watched = {
        str(item.get("symbol") or "") for item in market_rows if item.get("symbol")
    }
    portfolios = {
        portfolio_id: _hourly_portfolio(cycle, watched=watched)
        for portfolio_id, cycle in cycles.items()
    }
    anomalies = _hourly_anomalies(
        wrappers={"rule": rule, "hermes": hermes},
        cycles=cycles,
        market_context=market_context,
        portfolios=portfolios,
    )
    fingerprint = _hourly_fingerprint(anomalies)
    summary = {
        key: sum(
            _non_negative_int(cycle.get("summary", {}).get(key))
            for cycle in cycles.values()
            if isinstance(cycle.get("summary"), dict)
        )
        for key in ("symbols", "signals", "fills", "skipped", "failed")
    }
    return {
        "exitCode": max(
            int(rule.get("exitCode", 1)),
            int(hermes.get("exitCode", 1)),
        ),
        "briefing": {
            "kind": "hourly",
            "observedAt": observed_at.isoformat(),
            "isFinal": False,
        },
        "cycle": {
            "comparison": True,
            "summary": summary,
            "hourlyWatchV1": {
                "schemaVersion": 1,
                "businessDate": local.date().isoformat(),
                "observedAt": observed_at.isoformat(),
                "scope": "frozen candidate pools and stored session bars; not market-wide",
                "purpose": (
                    "Find operational gaps and hindsight review candidates. "
                    "Never infer a missed executable buy from a later price move."
                ),
                "marketContext": market_context,
                "portfolios": portfolios,
                "anomalies": anomalies,
                "fingerprint": fingerprint,
            },
        },
    }


def _required_aware_timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be datetime text")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone offset")
    return parsed


def _workflow_cycle(wrapper: dict[str, Any]) -> dict[str, Any]:
    cycle = wrapper.get("cycle")
    if not isinstance(cycle, dict):
        raise TypeError("hourly market workflow cycle is missing")
    return cycle


def _hourly_market_context(*cycles: dict[str, Any]) -> dict[str, Any]:
    fallback: dict[str, Any] | None = None
    for cycle in cycles:
        value = cycle.get("marketContext")
        if not isinstance(value, dict):
            continue
        if value.get("status") == "ok":
            return value
        fallback = fallback or value
    return fallback or {"status": "unavailable", "error": "marketContext missing"}


def _hourly_portfolio(
    cycle: dict[str, Any], *, watched: set[str]
) -> dict[str, Any]:
    review = cycle.get("intradayReview")
    review = review if isinstance(review, dict) else {}
    details = review.get("symbolsDetail")
    details = details if isinstance(details, (list, tuple)) else ()
    states = []
    for item in details:
        if not isinstance(item, dict) or str(item.get("symbol") or "") not in watched:
            continue
        state = {
            key: item.get(key)
            for key in (
                "symbol",
                "firstReason",
                "lastReason",
                "reasonClass",
                "transitionCount",
                "buyFills",
                "sellFills",
                "armRejectDetail",
                "armRejectAt",
            )
        }
        if isinstance(item.get("eventGateShadow"), dict):
            state["eventGateShadow"] = item["eventGateShadow"]
            state["eventGateAt"] = item.get("eventGateAt")
        states.append(state)
    return {
        key: cycle.get(key)
        for key in (
            "portfolioId",
            "equity",
            "realizedPnl",
            "unrealizedPnl",
            "cashBalance",
            "consecutiveApiErrors",
            "summary",
            "evaluationPool",
        )
        if key in cycle
    } | {
        "review": {
            key: review.get(key)
            for key in (
                "cycles",
                "symbols",
                "buyFills",
                "sellFills",
                "lastReasons",
                "reasonClasses",
            )
            if key in review
        },
        "symbolStates": sorted(states, key=lambda item: str(item.get("symbol") or "")),
    }


def _hourly_anomalies(
    *,
    wrappers: dict[str, dict[str, Any]],
    cycles: dict[str, dict[str, Any]],
    market_context: dict[str, Any],
    portfolios: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    anomalies: list[dict[str, Any]] = []
    for portfolio_id, cycle in cycles.items():
        summary = cycle.get("summary")
        summary = summary if isinstance(summary, dict) else {}
        failed = _non_negative_int(summary.get("failed"))
        api_errors = _non_negative_int(cycle.get("consecutiveApiErrors"))
        exit_code = int(wrappers[portfolio_id].get("exitCode", 1))
        if exit_code or failed or api_errors:
            anomalies.append(
                {
                    "kind": "operational-error",
                    "severity": "critical" if exit_code else "warning",
                    "portfolio": portfolio_id,
                    "exitCode": exit_code,
                    "failed": failed,
                    "consecutiveApiErrors": api_errors,
                }
            )
        review = portfolios[portfolio_id].get("review")
        review = review if isinstance(review, dict) else {}
        classes = review.get("reasonClasses")
        classes = classes if isinstance(classes, dict) else {}
        error_count = _non_negative_int(classes.get("error"))
        missing_count = _non_negative_int(classes.get("missing-data"))
        if error_count or missing_count:
            anomalies.append(
                {
                    "kind": "data-quality",
                    "severity": "warning",
                    "portfolio": portfolio_id,
                    "errors": error_count,
                    "missingData": missing_count,
                }
            )

    if market_context.get("status") != "ok":
        anomalies.append(
            {
                "kind": "market-context-unavailable",
                "severity": "warning",
                "status": str(market_context.get("status") or "missing"),
                "error": str(market_context.get("error") or "")[:200],
            }
        )
        return _sort_hourly_anomalies(anomalies)

    benchmarks = [
        item
        for item in market_context.get("benchmarks", ())
        if isinstance(item, dict)
    ]
    symbols = [
        item for item in market_context.get("symbols", ()) if isinstance(item, dict)
    ]
    missing = sorted(
        str(item.get("symbol") or "unknown")
        for item in (*benchmarks, *symbols)
        if item.get("coverage") != "session-1m"
    )
    if missing:
        anomalies.append(
            {
                "kind": "minute-coverage-gap",
                "severity": "warning",
                "count": len(missing),
                "symbols": missing[:15],
            }
        )

    benchmark_rates = [
        (str(item.get("symbol") or "unknown"), _hourly_rate(item.get("vsOpen")))
        for item in benchmarks
    ]
    benchmark_rates = [(symbol, rate) for symbol, rate in benchmark_rates if rate is not None]
    for symbol, rate in benchmark_rates:
        if abs(rate) >= HOURLY_MARKET_MOVE:
            anomalies.append(
                {
                    "kind": "benchmark-move",
                    "severity": "warning",
                    "symbol": symbol,
                    "vsOpen": str(rate),
                    "bucket": _hourly_rate_bucket(rate),
                }
            )
    if benchmark_rates:
        low = min(benchmark_rates, key=lambda item: item[1])
        high = max(benchmark_rates, key=lambda item: item[1])
        if high[1] - low[1] >= HOURLY_MARKET_DIVERGENCE:
            anomalies.append(
                {
                    "kind": "benchmark-divergence",
                    "severity": "warning",
                    "lowSymbol": low[0],
                    "lowVsOpen": str(low[1]),
                    "highSymbol": high[0],
                    "highVsOpen": str(high[1]),
                    "bucket": _hourly_rate_bucket(high[1] - low[1]),
                }
            )

    baseline = next(
        (rate for symbol, rate in benchmark_rates if symbol == "069500"),
        benchmark_rates[0][1] if benchmark_rates else Decimal(0),
    )
    states = {
        portfolio_id: {
            str(item.get("symbol") or ""): item
            for item in portfolio.get("symbolStates", ())
            if isinstance(item, dict)
        }
        for portfolio_id, portfolio in portfolios.items()
    }
    for row in symbols:
        symbol = str(row.get("symbol") or "")
        rate = _hourly_rate(row.get("vsOpen"))
        if not symbol or rate is None:
            continue
        relative = rate - baseline
        symbol_states = [
            (portfolio_id, values[symbol])
            for portfolio_id, values in states.items()
            if symbol in values
        ]
        bought = any(
            _non_negative_int(state.get("buyFills")) > 0
            for _, state in symbol_states
        )
        if (
            bought
            or rate < HOURLY_MISSED_MOVE
            or relative < HOURLY_MISSED_RELATIVE_MOVE
        ):
            continue
        anomalies.append(
            {
                "kind": "hindsight-review-candidate",
                "severity": "warning",
                "symbol": symbol,
                "name": str(row.get("name") or symbol),
                "vsOpen": str(rate),
                "vsBenchmark": str(relative),
                "bucket": _hourly_rate_bucket(rate),
                "states": [
                    {
                        "portfolio": portfolio_id,
                        "lastReason": state.get("lastReason"),
                        "reasonClass": state.get("reasonClass"),
                        "armRejectDetail": state.get("armRejectDetail"),
                        **(
                            {"eventGateShadow": state["eventGateShadow"]}
                            if isinstance(state.get("eventGateShadow"), dict)
                            else {}
                        ),
                    }
                    for portfolio_id, state in symbol_states
                ],
                "meaning": (
                    "later outperformance after no observed BUY; review only, "
                    "not proof an executable entry was missed"
                ),
            }
        )
    return _sort_hourly_anomalies(anomalies)


def _hourly_rate(value: object) -> Decimal | None:
    parsed = _decimal(value)
    if parsed is None or not parsed.is_finite():
        return None
    return parsed


def _hourly_rate_bucket(value: Decimal) -> str:
    percent = int(abs(value) * 100)
    lower = (percent // 2) * 2
    direction = "up" if value >= 0 else "down"
    return f"{direction}:{lower}-{lower + 2}pct"


def _sort_hourly_anomalies(
    anomalies: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return sorted(
        anomalies,
        key=lambda item: (
            str(item.get("kind") or ""),
            str(item.get("portfolio") or ""),
            str(item.get("symbol") or item.get("lowSymbol") or ""),
        ),
    )


def _hourly_fingerprint(anomalies: list[dict[str, Any]]) -> str:
    identity = []
    for item in anomalies:
        row = {
            key: item.get(key)
            for key in (
                "kind",
                "severity",
                "portfolio",
                "symbol",
                "lowSymbol",
                "highSymbol",
                "bucket",
                "count",
                "errors",
                "missingData",
                "failed",
                "consecutiveApiErrors",
                "status",
            )
            if key in item
        }
        states = item.get("states")
        if isinstance(states, list):
            row["states"] = [
                {
                    key: state.get(key)
                    for key in ("portfolio", "lastReason", "reasonClass")
                    if key in state
                }
                for state in states
                if isinstance(state, dict)
            ]
        identity.append(row)
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str)
    return sha256(encoded.encode()).hexdigest()


def _hourly_watch_summary(watch: dict[str, Any], *, status: str) -> str:
    observed_at = str(watch.get("observedAt") or "unknown")
    anomalies = watch.get("anomalies")
    anomalies = anomalies if isinstance(anomalies, list) else []
    if not anomalies:
        return f"시간별 자동 점검 {observed_at}: 새 특이사항 없음. Telegram 생략."
    labels = sorted({str(item.get("kind") or "unknown") for item in anomalies})
    action = (
        "Hermes 심층분석 queue 등록"
        if status == "queued"
        else "직전 점검과 동일하여 Telegram 생략"
    )
    return (
        f"시간별 자동 점검 {observed_at}: 특이사항 {len(anomalies)}건 "
        f"({', '.join(labels)}). {action}."
    )


def _latest_hourly_fingerprint(
    ledger: PaperLedgerStore, business_date: str
) -> str | None:
    for run in ledger.recent_automation_runs(
        limit=20, run_type=HOURLY_WATCH_RUN_TYPE
    ):
        details = run.get("details")
        if not isinstance(details, dict):
            continue
        if str(details.get("businessDate") or "") != business_date:
            continue
        value = details.get("fingerprint")
        if isinstance(value, str):
            return value
    return None


def _prior_hourly_reviews(
    ledger: PaperLedgerStore,
    *,
    business_date: str,
    observed_at: datetime,
) -> dict[str, Any]:
    day = date.fromisoformat(business_date)
    candidates = ledger.recent_hourly_panel_reviews(
        business_date=day,
        before=observed_at,
        limit=HOURLY_PRIOR_REVIEW_LIMIT,
    )
    for run in ledger.recent_automation_runs(
        limit=50, run_type=HOURLY_WATCH_RUN_TYPE
    ):
        stage = str(run.get("stage") or "")
        if stage in {"queued", "no-anomaly", "unchanged-anomaly"}:
            continue
        details = run.get("details")
        if not isinstance(details, dict):
            continue
        assistant = details.get("assistant")
        if not isinstance(assistant, str) or not assistant.strip():
            continue
        finished_at = _required_aware_timestamp(run.get("finishedAt"), "finishedAt")
        run_day = str(details.get("businessDate") or "")
        if not run_day:
            run_day = finished_at.astimezone(ZoneInfo("Asia/Seoul")).date().isoformat()
        if run_day != business_date or finished_at >= observed_at:
            continue
        symbol = details.get("symbol")
        candidates.append(
            {
                "reviewId": str(run.get("runId") or ""),
                "source": "hourly-audit",
                "observedAt": str(
                    details.get("marketCutoff") or finished_at.isoformat()
                ),
                "finishedAt": finished_at.isoformat(),
                "fingerprint": str(details.get("fingerprint") or ""),
                "anomalyKinds": [stage],
                "symbols": [str(symbol)] if symbol else [],
                "conclusion": assistant,
                "totalTokens": int(run.get("totalTokens") or 0),
            }
        )
    candidates.sort(
        key=lambda item: (
            str(item.get("finishedAt") or ""),
            str(item.get("reviewId") or ""),
        ),
        reverse=True,
    )
    compact: list[dict[str, Any]] = []
    seen: set[str] = set()
    truncated = False
    for item in candidates:
        conclusion = str(item.get("conclusion") or "").strip()
        if not conclusion or conclusion in seen:
            continue
        seen.add(conclusion)
        if len(conclusion) > HOURLY_PRIOR_CONCLUSION_LIMIT:
            conclusion = conclusion[: HOURLY_PRIOR_CONCLUSION_LIMIT - 1].rstrip() + "…"
            truncated = True
        compact.append(
            {
                key: item.get(key)
                for key in (
                    "reviewId",
                    "source",
                    "observedAt",
                    "anomalyKinds",
                    "symbols",
                    "conclusion",
                )
            }
        )
        if len(compact) >= HOURLY_PRIOR_REVIEW_LIMIT:
            truncated = truncated or len(candidates) > len(compact)
            break
    compact.reverse()
    return {
        "schemaVersion": 1,
        "sameBusinessDate": business_date,
        "items": compact,
        "included": len(compact),
        "truncated": truncated,
        "instruction": (
            "Compare current evidence with these prior conclusions. Report only "
            "new or changed facts; do not restate unchanged causes or experiments."
        ),
    }


def _compact_panel_cycle(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    compact = {
        key: (
            _compact_intraday_review(value.get(key))
            if key == "intradayReview"
            else value.get(key)
        )
        for key in (
            "portfolioId",
            "startedAt",
            "finishedAt",
            "dailyReturnRate",
            "equity",
            "realizedPnl",
            "unrealizedPnl",
            "totalCosts",
            "initialCash",
            "cashBalance",
            "consecutiveApiErrors",
            "summary",
            "sessionAccountingV1",
            "intradayReview",
            "intradaySample",
            "universe",
            "evaluationPool",
        )
        if key in value
    }
    universe = compact.get("universe")
    if isinstance(universe, dict):
        compact["universe"] = {
            **universe,
            "cacheHit": universe.get("runId") is None
            and universe.get("refreshed") is False,
            "cacheMeaning": (
                "same-day freeze. runId is set only when the selector refreshes."
            ),
        }
    return compact


def _panel_market_context(*cycles: object) -> dict[str, Any] | None:
    for cycle in cycles:
        if isinstance(cycle, dict):
            value = cycle.get("marketContext")
            if isinstance(value, dict) and value:
                return value
    return None


def _compact_intraday_review(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    details = value.get("symbolsDetail")
    details = details if isinstance(details, (list, tuple)) else ()
    compact_details = []
    for row in sorted(
        (item for item in details if isinstance(item, dict)),
        key=lambda item: (-int(item.get("transitionCount") or 0), str(item.get("symbol") or "")),
    )[:5]:
        reason_counts = row.get("reasonCounts")
        reason_counts = reason_counts if isinstance(reason_counts, dict) else {}
        compact_details.append(
            {
                **{
                    key: row.get(key)
                    for key in (
                        "symbol",
                        "firstReason",
                        "lastReason",
                        "firstObservedAt",
                        "lastObservedAt",
                        "transitionCount",
                        "reasonClass",
                        "buyFills",
                        "sellFills",
                        "reasonPath",
                        "armRejectDetail",
                        "armRejectAt",
                        "eventGateShadow",
                        "eventGateAt",
                    )
                },
                "reasonCounts": dict(
                    sorted(
                        reason_counts.items(),
                        key=lambda item: (-int(item[1]), str(item[0])),
                    )[:5]
                ),
            }
        )
    changed = value.get("changedFacts")
    changed = changed if isinstance(changed, (list, tuple)) else ()
    compact_changed = tuple(
        {
            key: item.get(key)
            for key in ("symbol", "from", "to", "transitions")
        }
        for item in changed
        if isinstance(item, dict)
    )
    return {
        key: value.get(key)
        for key in (
            "schemaVersion",
            "fillScope",
            "purpose",
            "cycles",
            "symbols",
            "buyFills",
            "sellFills",
            "lastReasons",
            "reasonClasses",
        )
        if key in value
    } | {
        "changedFacts": compact_changed,
        "changedFactsCount": len(compact_changed),
        "changedFactsComplete": True,
        "symbolsDetail": tuple(compact_details),
    }


_DAILY_PANEL_STAGES = {
    "independent:gpt",
    "independent:grok",
    "independent:gemini",
    "review:gpt",
    "review:grok",
    "review:gemini",
    "judge:hermes",
}


def _required_panel_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TypeError(f"daily panel {field} must be non-empty text")
    return value.strip()


def _daily_panel_opinions(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise TypeError("daily panel opinions must be a list")
    opinions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        opinion = _daily_panel_opinion(item)
        stage = str(opinion["stage"])
        if stage not in _DAILY_PANEL_STAGES or stage in seen:
            raise ValueError("daily panel stages must be complete and unique")
        seen.add(stage)
        opinions.append(opinion)
    if seen != _DAILY_PANEL_STAGES:
        raise ValueError("daily panel requires seven complete opinions")
    return opinions


def _daily_panel_opinion(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("daily panel opinion must be an object")
    stage = _required_panel_text(value.get("stage"), "stage")
    if stage not in _DAILY_PANEL_STAGES:
        raise ValueError("unknown daily panel stage")
    return {
        "stage": stage,
        "role": _required_panel_text(value.get("role"), "role"),
        "provider": _required_panel_text(value.get("provider"), "provider"),
        "model": _required_panel_text(value.get("model"), "model"),
        "content": _required_panel_text(value.get("content"), "content")[:12000],
        "started_at": _required_datetime(value, "startedAt"),
        "finished_at": _required_datetime(value, "finishedAt"),
        "prompt_tokens": _required_int(value, "promptTokens"),
        "completion_tokens": _required_int(value, "completionTokens"),
        "total_tokens": _required_int(value, "totalTokens"),
        "cache_read_tokens": _required_int(value, "cacheReadTokens"),
        "cache_write_tokens": _required_int(value, "cacheWriteTokens"),
    }


def _evaluate_risk_payload(payload: dict[str, Any]) -> dict[str, object]:
    manager = RiskManager(RiskLimits())
    kind = payload.get("kind")
    if kind == "trade":
        signal_payload = _required_mapping(payload, "signal")
        context_payload = _required_mapping(payload, "context")
        signal = TradeSignal(
            signal_id=_required_text(signal_payload, "signalId"),
            symbol=_required_text(signal_payload, "symbol"),
            side=Side(_required_text(signal_payload, "side")),
            reference_price=_required_decimal(signal_payload, "referencePrice"),
            quantity=_required_decimal(signal_payload, "quantity"),
            reason=_required_text(signal_payload, "reason"),
        )
        context = RiskContext(
            now=_required_datetime(context_payload, "now"),
            market_close_at=_optional_datetime(context_payload.get("marketCloseAt")),
            market_is_business_day=_required_bool(
                context_payload, "marketIsBusinessDay"
            ),
            position_notional=_required_decimal(context_payload, "positionNotional"),
            position_quantity=_required_decimal(context_payload, "positionQuantity"),
            available_cash=_optional_decimal(context_payload.get("availableCash")),
            daily_buy_count=_required_int(context_payload, "dailyBuyCount"),
            open_position_count=_required_int(context_payload, "openPositionCount"),
            daily_return_rate=_required_decimal(context_payload, "dailyReturnRate"),
            consecutive_api_errors=_required_int(
                context_payload, "consecutiveApiErrors"
            ),
            seen_signal_ids=frozenset(
                _required_text_list(context_payload, "seenSignalIds")
            ),
            new_buys_allowed=_required_bool(context_payload, "newBuysAllowed"),
            advisor_status=_optional_text(context_payload.get("advisorStatus")),
            advisor_rationale=_optional_text(context_payload.get("advisorRationale")),
        )
        decision = manager.evaluate(signal, context)
    elif kind == "universe":
        candidate_payload = _required_mapping(payload, "candidate")
        context_payload = _required_mapping(payload, "context")
        candidate = UniverseCandidateRisk(
            symbol=_required_text(candidate_payload, "symbol"),
            reference_price=_required_decimal(candidate_payload, "referencePrice"),
            security_type=_required_text(candidate_payload, "securityType"),
            is_common_share=_required_bool(candidate_payload, "isCommonShare"),
            status=_required_text(candidate_payload, "status"),
            trading_suspended=_required_bool(candidate_payload, "tradingSuspended"),
        )
        context = UniverseRiskContext(
            quantity=_required_decimal(context_payload, "quantity"),
            available_cash=_required_decimal(context_payload, "availableCash"),
            daily_return_rate=_required_decimal(context_payload, "dailyReturnRate"),
            consecutive_api_errors=_required_int(
                context_payload, "consecutiveApiErrors"
            ),
        )
        decision = manager.evaluate_universe_candidate(candidate, context)
    else:
        raise ValueError("RiskManager workflow kind must be trade or universe")
    return {
        "ok": True,
        "approved": decision.approved,
        "violations": list(decision.violations),
    }


def _risk_audit_payload(payload: dict[str, Any]) -> dict[str, object]:
    return {
        "approved": _required_bool(payload, "approved"),
        "violations": _required_text_list(payload, "violations"),
    }


def _required_mapping(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    if not isinstance(value, dict):
        raise TypeError(f"RiskManager {key} must be an object")
    return value


def _required_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TypeError(f"RiskManager {key} must be non-empty text")
    return value


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("RiskManager optional text is invalid")
    return value


def _required_bool(payload: dict[str, Any], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise TypeError(f"RiskManager {key} must be boolean")
    return value


def _required_int(payload: dict[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError(f"RiskManager {key} must be a non-negative integer")
    return value


def _required_text_list(payload: dict[str, Any], key: str) -> list[str]:
    value = payload.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise TypeError(f"RiskManager {key} must be a text list")
    return value


def _required_decimal(payload: dict[str, Any], key: str) -> Decimal:
    value = _decimal(payload.get(key))
    if value is None:
        raise TypeError(f"RiskManager {key} must be decimal")
    return value


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    parsed = _decimal(value)
    if parsed is None:
        raise TypeError("RiskManager optional decimal is invalid")
    return parsed


def _required_datetime(payload: dict[str, Any], key: str) -> datetime:
    value = payload.get(key)
    if not isinstance(value, str):
        raise TypeError(f"RiskManager {key} must be datetime text")
    parsed = _optional_datetime(value)
    if parsed is None:
        raise TypeError(f"RiskManager {key} must be datetime text")
    return parsed


def _optional_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("RiskManager datetime is invalid")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("RiskManager datetime must include timezone")
    return parsed


def _required_result(payload: dict[str, Any]) -> dict[str, Any]:
    result = payload.get("result")
    if not isinstance(result, dict):
        raise TypeError("workflow report requires result JSON")
    return result


def automation_response(
    method: str,
    path: str,
    service: DailyAutomation,
    *,
    market_service: MarketScanAutomation | None = None,
    intraday_service: IntradayPaperAutomation | None = None,
    workflow_service: WorkflowTaskService | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    normalized = urlsplit(path).path
    if normalized == "/healthz":
        if method != "GET":
            return 405, {"ok": False, "error": "method not allowed"}
        return 200, {"status": "ok"}
    if normalized.startswith("/workflow/") and workflow_service is not None:
        if method != "POST":
            return 405, {"ok": False, "error": "method not allowed"}
        try:
            return 200, workflow_service.run(normalized, payload or {})
        except AutomationBusy as error:
            return 409, {"ok": False, "error": str(error)}
        except (RuntimeError, TypeError, ValueError) as error:
            return 502, {"ok": False, "error": str(error)}
    if normalized == "/run-daily":
        selected_service: (
            DailyAutomation | MarketScanAutomation | IntradayPaperAutomation
        ) = service
    elif normalized == "/run-market-scan" and market_service is not None:
        selected_service = market_service
    elif normalized == "/run-paper-cycle" and intraday_service is not None:
        selected_service = intraday_service
    else:
        return 404, {"ok": False, "error": "not found"}
    if method != "POST":
        return 405, {"ok": False, "error": "method not allowed"}
    try:
        return 200, selected_service.run()
    except AutomationBusy as error:
        return 409, {"ok": False, "error": str(error)}
    except RuntimeError as error:
        return 502, {"ok": False, "error": str(error)}


def serve_automation(
    *,
    host: str,
    port: int,
    service: DailyAutomation,
    market_service: MarketScanAutomation | None = None,
    intraday_service: IntradayPaperAutomation | None = None,
    workflow_service: WorkflowTaskService | None = None,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._respond("GET")

        def do_POST(self) -> None:
            self._respond("POST")

        def _respond(self, method: str) -> None:
            payload: dict[str, Any] = {}
            if method == "POST":
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    raw = self.rfile.read(min(length, 1_048_576))
                    try:
                        decoded = json.loads(raw)
                    except json.JSONDecodeError:
                        decoded = None
                    if not isinstance(decoded, dict):
                        self._write(400, {"ok": False, "error": "invalid JSON body"})
                        return
                    payload = decoded
            status, payload = automation_response(
                method,
                self.path,
                service,
                market_service=market_service,
                intraday_service=intraday_service,
                workflow_service=workflow_service,
                payload=payload,
            )
            self._write(status, payload)

        def _write(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    ThreadingHTTPServer((host, port), Handler).serve_forever()


def _load_json(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _record_automation_run_from_env(run: AutomationRunLog) -> str:
    settings = Settings.from_env()
    ledger = open_paper_ledger(
        postgres_parameters=settings.postgres_connection_parameters(),
        sqlite_path=settings.paper_db_path,
        initialize_schema=False,
    )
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


def _open_panel_ledger_from_env() -> PaperLedgerStore:
    settings = Settings.from_env()
    return open_paper_ledger(
        postgres_parameters=settings.postgres_connection_parameters(),
        sqlite_path=settings.paper_db_path,
        initialize_schema=False,
    )


def _hermes_analysis(value: str | HermesAnalysis) -> HermesAnalysis:
    if isinstance(value, HermesAnalysis):
        return value
    if not isinstance(value, str):
        raise TypeError("Hermes analyzer returned invalid result")
    content = value.strip()
    if not content:
        raise RuntimeError("Hermes analyzer returned empty content")
    return HermesAnalysis(content=content[:4000])


def _hermes_usage(analysis: HermesAnalysis) -> dict[str, int]:
    return {
        "promptTokens": analysis.prompt_tokens,
        "completionTokens": analysis.completion_tokens,
        "totalTokens": analysis.total_tokens,
    }


def _flow_status(context: dict[str, Any], result: dict[str, Any] | None) -> str:
    requested = context.get("status")
    if requested in {"failed", "skipped"}:
        return str(requested)
    if isinstance(result, dict) and result.get("skipped") is True:
        return "skipped"
    if isinstance(result, dict) and result.get("ok") is False:
        return "failed"
    return "succeeded"


def _flow_usage(result: dict[str, Any] | None) -> tuple[int, int, int]:
    usage = result.get("hermesUsage") if isinstance(result, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    prompt = _token_count(usage.get("promptTokens"))
    completion = _token_count(usage.get("completionTokens"))
    total = max(_token_count(usage.get("totalTokens")), prompt + completion)
    return prompt, completion, total


def _flow_audit_details(
    path: str,
    context: dict[str, Any],
    payload: dict[str, Any],
    result: dict[str, Any] | None,
) -> dict[str, object]:
    details: dict[str, object] = {
        "orchestrator": "n8n",
        "endpoint": path,
    }
    for source, target in (
        ("workflowId", "workflowId"),
        ("executionId", "executionId"),
        ("trigger", "trigger"),
        ("portfolioId", "portfolioId"),
        ("interval", "interval"),
        ("parentExecutionId", "parentExecutionId"),
    ):
        value = context.get(source)
        if isinstance(value, (str, int, float, bool)):
            details[target] = value
    if isinstance(result, dict):
        for source, target in (
            ("exitCode", "exitCode"),
            ("accepted", "telegramAccepted"),
            ("skipped", "skipped"),
            ("reason", "reason"),
        ):
            value = result.get(source)
            if isinstance(value, (str, int, float, bool)):
                details[target] = value
        cycle = result.get("cycle")
        cycle = cycle if isinstance(cycle, dict) else {}
        summary = cycle.get("summary")
        summary = summary if isinstance(summary, dict) else {}
        for key in ("symbols", "signals", "fills", "skipped", "failed"):
            if key in summary:
                details[key] = _non_negative_int(summary.get(key))
        evaluation_pool = cycle.get("evaluationPool")
        evaluation_pool = (
            evaluation_pool if isinstance(evaluation_pool, dict) else {}
        )
        role = evaluation_pool.get("role")
        if isinstance(role, str):
            details["evaluationPoolRole"] = role
        if "symbolCount" in evaluation_pool:
            details["evaluationPoolSymbols"] = _non_negative_int(
                evaluation_pool.get("symbolCount")
            )
        directly_comparable = evaluation_pool.get("directlyComparable")
        if isinstance(directly_comparable, bool):
            details["directlyComparable"] = directly_comparable
        decisions = sorted(set(_collect_decision_ids(result)))
        if decisions:
            details["riskDecisionIds"] = decisions[:100]
        if path in (
            "/workflow/risk-manager-evaluate",
            "/workflow/risk-manager-audit",
        ):
            details["approved"] = bool(result.get("approved"))
            violations = result.get("violations")
            if isinstance(violations, list) and all(
                isinstance(value, str) for value in violations
            ):
                details["violations"] = violations
    if path in (
        "/workflow/risk-manager-evaluate",
        "/workflow/risk-manager-audit",
    ):
        kind = payload.get("kind")
        if isinstance(kind, str):
            details["riskKind"] = kind
        entity = payload.get("signal") if kind == "trade" else payload.get("candidate")
        if isinstance(entity, dict) and isinstance(entity.get("symbol"), str):
            details["symbol"] = entity["symbol"]
        elif isinstance(payload.get("symbol"), str):
            details["symbol"] = payload["symbol"]
    if path == "/workflow/report-failure":
        details["failure"] = _workflow_failure(payload)["details"]
    return details


def _workflow_failure(payload: dict[str, Any]) -> dict[str, object]:
    """Build a Telegram-safe failure summary and a compact audit record."""
    context = payload.get("_workflow")
    context = context if isinstance(context, dict) else {}
    response = payload.get("response")
    response = response if isinstance(response, dict) else {}
    cycle = response.get("cycle")
    cycle = cycle if isinstance(cycle, dict) else {}
    summary = cycle.get("summary")
    summary = summary if isinstance(summary, dict) else {}

    lines = ["n8n workflow 실패"]
    workflow_id = _compact_text(context.get("workflowId")) or "unknown"
    execution_id = _compact_text(context.get("executionId")) or "unknown"
    stage = _compact_text(context.get("stage")) or "unknown"
    lines.append(f"workflow: {workflow_id} / execution: {execution_id}")
    scope = " · ".join(
        value
        for value in (
            _compact_text(context.get("portfolioId")),
            _compact_text(context.get("interval")),
        )
        if value
    )
    lines.append(f"단계: {stage}" + (f" ({scope})" if scope else ""))

    details: dict[str, object] = {"stage": stage}
    exit_code = response.get("exitCode")
    if isinstance(exit_code, int):
        lines.append(f"cycle 종료 코드: {exit_code}")
        details["exitCode"] = exit_code
    for key in ("statusCode", "httpCode", "executionId"):
        value = response.get(key)
        if isinstance(value, (str, int, float, bool)):
            details[f"upstream{key[0].upper()}{key[1:]}"] = value

    if summary:
        symbols = _non_negative_int(summary.get("symbols"))
        failed = _non_negative_int(summary.get("failed"))
        if failed:
            lines.append(f"종목 처리 실패: {failed}/{symbols or '?'}")
        details["summary"] = {
            key: _non_negative_int(summary.get(key))
            for key in ("symbols", "signals", "fills", "skipped", "failed")
            if key in summary
        }

    errors = _workflow_failure_errors(response, cycle)
    if errors:
        lines.extend(f"{symbol} 오류: {error}" for symbol, error in errors)
        details["errors"] = [
            {"symbol": symbol, "error": error} for symbol, error in errors
        ]
    elif error := _compact_text(cycle.get("error") or response.get("error"), 300):
        lines.append(f"원인: {error}")
        details["error"] = error
    else:
        lines.append("상세 원인: n8n execution 및 automation_run_logs 확인")

    severity = "warning" if exit_code == 3 else "critical"
    return {
        "message": "\n".join(lines),
        "details": details,
        "severity": severity,
    }


def _workflow_failure_errors(
    response: dict[str, Any], cycle: dict[str, Any]
) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    items = cycle.get("items")
    items = items if isinstance(items, list) else response.get("items")
    if not isinstance(items, list):
        return values
    for item in items:
        if not isinstance(item, dict):
            continue
        error = _compact_text(item.get("error"), 300)
        if error:
            values.append((_compact_text(item.get("symbol")) or "unknown", error))
        if len(values) == 5:
            break
    return values


def _compact_text(value: object, limit: int = 120) -> str | None:
    if not isinstance(value, (str, int, float, bool)):
        return None
    text = str(value).replace("\n", " ").strip()
    return text[:limit] if text else None


def _collect_decision_ids(value: object) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"decisionId", "riskDecisionId"} and isinstance(child, str):
                found.append(child)
            elif key not in {"analysis", "opinion"}:
                found.extend(_collect_decision_ids(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_collect_decision_ids(child))
    return found


def _token_count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _hermes_analysis_from_response(payload: object) -> HermesAnalysis:
    if not isinstance(payload, dict):
        raise TypeError("Hermes API response must be JSON")
    try:
        content = payload["choices"][0]["message"]["content"].strip()
    except (AttributeError, IndexError, KeyError, TypeError) as error:
        raise RuntimeError("Hermes API response is missing content") from error
    if not content:
        raise RuntimeError("Hermes API returned empty content")
    usage = payload.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    prompt_tokens = _token_count(usage.get("prompt_tokens"))
    completion_tokens = _token_count(usage.get("completion_tokens"))
    total_tokens = max(
        _token_count(usage.get("total_tokens")),
        prompt_tokens + completion_tokens,
    )
    return HermesAnalysis(
        content=content[:4000],
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )


def _daily_run_details(cycle: dict[str, Any]) -> dict[str, object]:
    payload = cycle.get("cycle")
    payload = payload if isinstance(payload, dict) else {}
    summary = payload.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    return {
        "exitCode": cycle.get("exitCode"),
        "symbols": _non_negative_int(summary.get("symbols")),
        "signals": _non_negative_int(summary.get("signals")),
        "fills": _non_negative_int(summary.get("fills")),
        "skipped": _non_negative_int(summary.get("skipped")),
        "failed": _non_negative_int(summary.get("failed")),
    }


def _market_run_details(scan: dict[str, Any]) -> dict[str, object]:
    payload = scan.get("scan")
    payload = payload if isinstance(payload, dict) else {}
    markets = payload.get("markets")
    candidates = payload.get("candidates")
    errors = payload.get("errors")
    return {
        "exitCode": scan.get("exitCode"),
        "markets": len(markets) if isinstance(markets, list) else 0,
        "candidates": len(candidates) if isinstance(candidates, list) else 0,
        "errors": len(errors) if isinstance(errors, dict) else 0,
    }


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(parsed, 0)


def _decimal(value: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _grouped_number(value: Any) -> str:
    number = _decimal(value)
    if number is None:
        return "?"
    if number == number.to_integral_value():
        return format(number, ",.0f")
    return format(number, ",f").rstrip("0").rstrip(".")


def _higher_severity(current: str, candidate: str) -> str:
    rank = {"info": 0, "warning": 1, "critical": 2}
    return candidate if rank[candidate] > rank[current] else current


def _safe_error(error: Exception) -> str:
    return str(error).replace("\n", " ")[:500] or type(error).__name__


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("datetime must include timezone")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


# Approximate USD per 1M tokens (input, output) for direct API cost estimation.
_ESTIMATED_USD_PER_M_TOKENS: tuple[tuple[str, tuple[Decimal, Decimal]], ...] = (
    ("claude-opus", (Decimal("15.0"), Decimal("75.0"))),
    ("claude-sonnet", (Decimal("3.0"), Decimal("15.0"))),
    ("claude-haiku", (Decimal("1.0"), Decimal("5.0"))),
    ("gemini-4", (Decimal("2.5"), Decimal("15.0"))),
    ("gemini-3.8-flash", (Decimal("0.3"), Decimal("1.2"))),
    ("gemini-3", (Decimal("0.5"), Decimal("2.0"))),
    ("gemini-2.5-pro", (Decimal("1.25"), Decimal("10.0"))),
    ("gemini-2.5-flash", (Decimal("0.15"), Decimal("0.6"))),
)


def _estimate_usd_cost(
    provider_model: str, *, prompt_tokens: int, completion_tokens: int
) -> Decimal | None:
    lower = provider_model.lower()
    if lower.startswith("cursor-agent/"):
        return None
    for prefix, (in_rate, out_rate) in _ESTIMATED_USD_PER_M_TOKENS:
        if prefix in lower:
            return (
                Decimal(prompt_tokens) * in_rate
                + Decimal(completion_tokens) * out_rate
            ) / Decimal(1_000_000)
    return None


def _format_daily_briefing_footer(
    *,
    usage: dict[str, object] | None,
    context: dict[str, object] | None,
) -> str:
    sections: list[str] = []

    if isinstance(usage, dict):
        total_tok = _non_negative_int(usage.get("totalTokens"))
        prompt_tok = _non_negative_int(usage.get("promptTokens"))
        comp_tok = _non_negative_int(usage.get("completionTokens"))
        if total_tok > 0:
            lines = [
                "[오늘 토큰 사용량]",
                f"총 {total_tok:,} tok (입력 {prompt_tok:,} / 출력 {comp_tok:,})",
            ]
            est_total_usd = Decimal(0)
            has_est_usd = False
            panel_models = usage.get("panelModels")
            if isinstance(panel_models, dict):
                for key, raw in sorted(
                    panel_models.items(),
                    key=lambda item: -_non_negative_int(
                        item[1].get("totalTokens")
                        if isinstance(item[1], dict)
                        else 0
                    ),
                ):
                    if not isinstance(raw, dict):
                        continue
                    t = _non_negative_int(raw.get("totalTokens"))
                    p = _non_negative_int(raw.get("promptTokens"))
                    c = _non_negative_int(raw.get("completionTokens"))
                    calls = _non_negative_int(raw.get("calls"))
                    cost = _estimate_usd_cost(
                        str(key), prompt_tokens=p, completion_tokens=c
                    )
                    if cost is not None:
                        est_total_usd += cost
                        has_est_usd = True
                        tag = f"~${cost:.4f}"
                    elif str(key).startswith("cursor-agent/"):
                        tag = "Cursor CLI"
                    else:
                        tag = "API"
                    lines.append(f"- 패널 {key}: {t:,} tok ({calls}회, {tag})")
            run_logs = usage.get("automationRuns")
            if isinstance(run_logs, dict):
                for run_type, raw in sorted(
                    run_logs.items(),
                    key=lambda item: -_non_negative_int(
                        item[1].get("totalTokens")
                        if isinstance(item[1], dict)
                        else 0
                    ),
                ):
                    if not isinstance(raw, dict):
                        continue
                    t = _non_negative_int(raw.get("totalTokens"))
                    calls = _non_negative_int(raw.get("calls"))
                    lines.append(f"- {run_type}: {t:,} tok ({calls}회)")
            if has_est_usd:
                lines.append(f"- 직결 API 추정 비용: ~${est_total_usd:.4f}")
            sections.append("\n".join(lines))

    if isinstance(context, dict):
        accounting = context.get("sessionAccountingV1")
        portfolios = (
            accounting.get("portfolios")
            if isinstance(accounting, dict)
            else None
        )
        if isinstance(portfolios, dict):
            bal_lines = ["[모의 계좌 잔액]"]
            for pid, label in (("rule", "Rule"), ("hermes", "Hermes")):
                entry = portfolios.get(pid)
                if not isinstance(entry, dict):
                    continue
                cash = _grouped_number(entry.get("cash"))
                equity = _grouped_number(entry.get("equity"))
                open_cnt = _non_negative_int(entry.get("openPositionCount"))
                bal_lines.append(
                    f"- {label}: 총자산 {equity}원 / 현금 {cash}원 (보유 {open_cnt}종목)"
                )
            if len(bal_lines) > 1:
                sections.append("\n".join(bal_lines))

    return "\n\n".join(sections)


def _append_daily_panel_footer(
    content: str,
    *,
    panel_id: str,
    ledger: PaperLedgerStore,
    now: datetime,
) -> str:
    seoul_today = now.astimezone(ZoneInfo("Asia/Seoul")).date()
    usage: dict[str, object] | None = None
    context: dict[str, object] | None = None
    ctx_fn = getattr(ledger, "daily_panel_context", None)
    if callable(ctx_fn):
        try:
            raw_ctx = ctx_fn(panel_id)
            if isinstance(raw_ctx, dict):
                context = raw_ctx
        except Exception:  # noqa: BLE001
            logger.warning("daily panel context unavailable for footer")
    briefing = context.get("briefing") if isinstance(context, dict) else None
    kind = briefing.get("kind") if isinstance(briefing, dict) else "close"
    if kind != "close":
        return content
    usage_fn = getattr(ledger, "daily_token_usage", None)
    if callable(usage_fn):
        try:
            raw_usage = usage_fn(business_date=seoul_today)
            if isinstance(raw_usage, dict):
                usage = raw_usage
        except Exception:  # noqa: BLE001 - never break closing report on footer
            logger.warning("daily token usage summary unavailable")
    footer = _format_daily_briefing_footer(usage=usage, context=context)
    if not footer:
        return content
    max_total = 3950
    separator = "\n\n"
    if len(content) + len(separator) + len(footer) <= max_total:
        return f"{content}{separator}{footer}"
    budget = max(200, max_total - len(separator) - len(footer) - 1)
    return f"{content[:budget]}…{separator}{footer}"
