from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from .automation import HermesAnalysis
from .execution import HERMES_HUNTER_SIGNAL_REASON, TradeAdvice
from .llm import (
    DEFAULT_GEMINI_DECISION_MODEL,
    GeminiDecisionClient,
    JsonAnalyzer,
    MultiProviderAnalyzer,
    build_analyzer_from_env,
)
from .models import Candle, TradeSignal
from .paper import PaperLedgerStore
from .risk import RiskContext
from .v2_engine import ArmedTradePlan, DailySetupCandidate

HERMES_TRADE_PROMPT = (
    "너는 Toss Trader paper 포트폴리오의 능동적이고 규율 있는 퀀트 포트폴리오 "
    "매니저다. 제공된 JSON만 보고 진입 승인 여부와 확신도(conviction)·비중 배수"
    "(sizeMultiplier)를 결정하라. 도구를 호출하지 마라. "
    "필수 데이터·임박 이벤트·갭·손절가·리스크 한도·현금·시간 차단은 이미 코드와 "
    "RiskManager가 강제하므로, 사소한 노이즈를 이유로 과도하게 거부하지 마라. "
    "명확한 치명적 결격 사유가 없다면 기본적으로 승인(approved=true)하되, "
    "셋업의 질·추세 강도·수급 동조에 따라 sizeMultiplier(0.5~1.5)로 공격성을 조절하라: "
    "강한 추세/돌파/수급 동조는 high(1.25~1.5), 정상 셋업은 medium(1.0), "
    "약한 확인이나 역추세 반등은 low(0.5~0.75)를 사용하라. "
    "setup-v2의 missing-price-setup, rsi-chase, falling-knife는 참고 근거이며 "
    "그 위반만으로 자동 거부하지 마라. "
    "market.observedAt이 현재 판정 시각이다. 분봉이 observedAt까지 존재하면 "
    "최신 데이터가 정상 제공된 것이므로 DATA_MISSING으로 오판하지 마라. "
    "개장 초반(09:01~09:10)에는 previous5mAverageTradingValue가 null일 수 있다. "
    "이때는 dailyAverage5mTradingValue와 recent5mAverageTradingValue를 비교해 "
    "유동성을 평가하고, 직전 5분이 없다는 이유로 거부하지 마라. "
    "signal.reason이 Hermes Hunter momentum reclaim이면 첫 1시간의 상승·눌림·"
    "재돌파 유지력과 목표가 대비 손절 거리를 우선 검토하라. "
    "거부(approved=false)는 실제 치명적 위험(거래대금 사실상 고갈·주문참여율 25% "
    "초과, 명백한 장중 투매 붕괴, 필수 데이터 누락, 미반영 이벤트 위험)일 때만 "
    "사용하라. 허용 vetoCodes는 LIQUIDITY_TOO_THIN, MARKET_DIVERGENCE, "
    "DATA_MISSING, EVENT_RISK뿐이다. RECLAIM_LOST는 signal.reason이 "
    "Hermes Hunter momentum reclaim일 때만 허용한다. "
    'JSON 한 개만 응답하라: {"approved": true 또는 false, '
    '"conviction": "low"|"medium"|"high", "sizeMultiplier": 0.5~1.5, '
    '"rationale": "한국어 1~3문장", "vetoCodes": [], "evidence": {}}. '
    "직접적인 투자 권유와 수익 보장은 금지한다."
)

HERMES_MOMENTUM_SHADOW_PROMPT = (
    "너는 장중 눌림 재돌파 Hunter의 퀀트 스카우터다. 제공된 JSON만 보고 "
    "각 후보를 approve, watch, reject 중 하나로 분류하라. "
    "시장 동조, 상승 후 눌림의 질, 재돌파 유지력, 거래대금 가속, 손익비(목표가/손절폭)를 "
    "균형 있게 검토하고, 조건을 충족한 우량 돌파 후보는 적극적으로 approve하라. "
    "도구를 호출하지 마라. JSON 한 개만 응답하라: "
    '{"decisions":[{"symbol":"종목코드","verdict":"approve|watch|reject",'
    '"rationale":"한국어 1~2문장"}]}'
)


class HermesTradeAdvisor:
    def __init__(
        self,
        *,
        analyzer: JsonAnalyzer,
        audit: PaperLedgerStore,
        symbol_names: Mapping[str, str],
    ) -> None:
        self._analyzer = analyzer
        self._audit = audit
        self._symbol_names = dict(symbol_names)

    def advise(
        self,
        signal: TradeSignal,
        context: RiskContext,
        review: Mapping[str, object] | None = None,
    ) -> TradeAdvice:
        name = self._symbol_names.get(signal.symbol, "").strip()
        if not name:
            raise RuntimeError(f"company name missing for Hermes symbol: {signal.symbol}")
        started_at = datetime.now(UTC)
        usage = HermesAnalysis(content="")
        payload = {
            "signal": {
                "id": signal.signal_id,
                "symbol": signal.symbol,
                "name": name,
                "side": signal.side.value,
                "quantity": str(signal.quantity),
                "referencePrice": str(signal.reference_price),
                "notional": str(signal.notional),
                "reason": signal.reason,
            },
            "riskContext": {
                "marketIsBusinessDay": context.market_is_business_day,
                "marketCloseAt": (
                    context.market_close_at.isoformat()
                    if context.market_close_at is not None
                    else None
                ),
                "positionNotional": str(context.position_notional),
                "positionQuantity": str(context.position_quantity),
                "availableCash": (
                    str(context.available_cash)
                    if context.available_cash is not None
                    else None
                ),
                "dailyBuyCount": context.daily_buy_count,
                "dailyReturnRate": str(context.daily_return_rate),
                "consecutiveApiErrors": context.consecutive_api_errors,
                "newBuysAllowed": context.new_buys_allowed,
            },
        }
        if review:
            payload["market"] = dict(review)
        try:
            usage = self._analyzer.analyze(payload)
            advice, ignored_veto_codes = _parse_advice(
                usage.content, signal_reason=signal.reason
            )
            details: dict[str, object] = {
                "portfolioId": "hermes",
                "signalId": signal.signal_id,
                "symbol": signal.symbol,
                "side": signal.side.value,
                "approved": advice.approved,
                "conviction": advice.conviction,
                "sizeMultiplier": str(advice.size_multiplier),
                "rationale": advice.rationale,
                "vetoCodes": list(advice.veto_codes),
                "evidence": dict(advice.evidence or {}),
            }
            if ignored_veto_codes:
                details["ignoredVetoCodes"] = list(ignored_veto_codes)
            self._record(
                status="succeeded",
                started_at=started_at,
                usage=usage,
                details=details,
            )
            return advice
        except Exception as error:
            self._record(
                status="failed",
                started_at=started_at,
                usage=usage,
                error=str(error),
                details={
                    "portfolioId": "hermes",
                    "signalId": signal.signal_id,
                    "symbol": signal.symbol,
                    "side": signal.side.value,
                },
            )
            raise

    def _record(
        self,
        *,
        status: str,
        started_at: datetime,
        usage: HermesAnalysis,
        details: dict[str, object],
        error: str | None = None,
    ) -> None:
        self._audit.record_automation_run(
            run_type="hermes_trade",
            status=status,
            stage="decision" if status == "succeeded" else "hermes",
            started_at=started_at,
            finished_at=datetime.now(UTC),
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            error=error,
            details=details,
        )


def hermes_market_review(
    *,
    daily: Sequence[Candle],
    minutes: Sequence[Candle],
    candidate: DailySetupCandidate | None = None,
    plan: ArmedTradePlan | None = None,
    observed_at: datetime | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "daily": _compact_bars(daily, 30),
        "minutes": _compact_bars(minutes, 60),
    }
    if observed_at is not None:
        payload["observedAt"] = observed_at.isoformat()
    if candidate is not None:
        decision = candidate.decision
        flow = decision.flow_summary
        payload["setup"] = {
            "signalSession": candidate.signal_session.isoformat(),
            "close": str(candidate.close_price),
            "setupLow": str(candidate.setup_low),
            "atr14": str(candidate.atr14),
            "approved": decision.approved,
            "setups": [str(item) for item in decision.setups],
            "violations": list(decision.violations),
            "missingChecks": list(decision.missing_checks),
            "rsi14": str(decision.rsi14),
            "ma50": str(decision.ma50),
            "ma200": str(decision.ma200),
            "ma50Distance": str(decision.ma50_distance),
            "flowStars": decision.flow_stars,
            "valuationTier": str(decision.valuation_tier),
            "flow": None
            if flow is None
            else {
                "latestSession": flow.latest_session.isoformat(),
                "previous5dRatio": str(flow.previous_5d_ratio),
                "current5dRatio": str(flow.current_5d_ratio),
                "institutional5dRatio": str(flow.institutional_5d_ratio),
                "foreignReversal": flow.foreign_reversal,
                "institutionalConfirmed": flow.institutional_confirmed,
            },
        }
    if plan is not None:
        plan_payload: dict[str, object] = {
            "quantity": str(plan.quantity),
            "executionReference": str(plan.execution_reference),
            "entryPrice": str(plan.entry_price),
            "stopPrice": str(plan.stop_price),
            "plannedHeat": str(plan.planned_heat),
            "setups": [str(item) for item in plan.setups],
            "setupSession": plan.setup_session.isoformat(),
        }
        if plan.target_price is not None:
            plan_payload["targetPrice"] = str(plan.target_price)
        if plan.max_hold_sessions is not None:
            plan_payload["maxHoldSessions"] = plan.max_hold_sessions
        payload["plan"] = plan_payload
        recent = tuple(minutes[-5:])
        previous = tuple(minutes[-10:-5]) if len(minutes) >= 10 else ()
        if recent:
            recent_average = sum(
                (bar.close_price * bar.volume for bar in recent), Decimal(0)
            ) / len(recent)
            previous_average = (
                sum(
                    (bar.close_price * bar.volume for bar in previous),
                    Decimal(0),
                )
                / len(previous)
                if previous
                else None
            )
            daily_avg_5m: Decimal | None = None
            if daily:
                latest_daily = daily[-1]
                # Regular KRX session has ~78 five-minute bars (390 minutes)
                daily_avg_5m = (
                    latest_daily.close_price * latest_daily.volume / Decimal(78)
                )
            order_notional = plan.entry_price * plan.quantity
            payload["liquidity"] = {
                "sampleBars": len(recent),
                "recent5mAverageTradingValue": str(recent_average),
                "previous5mAverageTradingValue": (
                    str(previous_average)
                    if previous_average is not None
                    else None
                ),
                "dailyAverage5mTradingValue": (
                    str(daily_avg_5m) if daily_avg_5m is not None else None
                ),
                "tradingValueAcceleration": (
                    str(recent_average / previous_average)
                    if previous_average is not None and previous_average > 0
                    else None
                ),
                "recentVsDaily5mRatio": (
                    str(recent_average / daily_avg_5m)
                    if daily_avg_5m is not None and daily_avg_5m > 0
                    else None
                ),
                "orderNotional": str(order_notional),
                "orderParticipationRate": (
                    str(order_notional / recent_average)
                    if recent_average > 0
                    else None
                ),
            }
    return payload


def _compact_bars(candles: Sequence[Candle], limit: int) -> list[dict[str, str]]:
    return [
        {
            "t": candle.timestamp.isoformat(),
            "o": str(candle.open_price),
            "h": str(candle.high_price),
            "l": str(candle.low_price),
            "c": str(candle.close_price),
            "v": str(candle.volume),
        }
        for candle in candles[-limit:]
    ]


class GeminiDecisionTradeAnalyzer:
    """Zero-output-token trade decision analyzer powered by `gemini-decision-1`."""

    def __init__(self, client: GeminiDecisionClient) -> None:
        self._client = client

    def analyze(self, payload: dict[str, Any]) -> HermesAnalysis:
        signal = payload.get("signal")
        reason = (
            str(signal.get("reason") or "")
            if isinstance(signal, Mapping)
            else ""
        )
        is_hunter = reason == HERMES_HUNTER_SIGNAL_REASON
        veto_criteria = {
            "NONE": "No fatal disqualifier; signal can be approved.",
            "LIQUIDITY_TOO_THIN": (
                "Recent 5m trading value is near zero or order participation exceeds 25%."
            ),
            "MARKET_DIVERGENCE": (
                "Severe intraday sell-off or breakdown clearly contradicting the setup."
            ),
            "DATA_MISSING": "Essential price or liquidity inputs are absent.",
            "EVENT_RISK": "Confirmed imminent adverse corporate event.",
        }
        if is_hunter:
            veto_criteria["RECLAIM_LOST"] = (
                "Intraday momentum reclaim level has clearly failed."
            )
        questions: dict[str, dict[str, Any]] = {
            "approve_entry": {
                "type": "noul",
                "instructions": (
                    "Should this Korean equity paper-trading BUY signal be approved? "
                    "Hard safety limits (stop-loss, cash, heat, events, gap) are already "
                    "enforced deterministically. Default to Yes unless concrete fatal "
                    "liquidity collapse or severe intraday breakdown exists."
                ),
            },
            "conviction": {
                "type": "choice",
                "instructions": "Rate entry conviction for position size scaling.",
                "criteria": {
                    "high": (
                        "Strong uptrend/breakout above MA50 & MA200 with healthy "
                        "volume/liquidity and favorable R:R."
                    ),
                    "medium": "Valid standard setup with normal liquidity and no red flags.",
                    "low": (
                        "Marginal setup, weak volume, or stretched entry needing smaller size."
                    ),
                },
            },
            "veto_code": {
                "type": "choice",
                "instructions": (
                    "Pick the primary fatal veto code if rejecting, or NONE if approving."
                ),
                "criteria": veto_criteria,
            },
        }
        result = self._client.decide(
            input_text=json.dumps(payload, ensure_ascii=False, default=str),
            questions=questions,
        )
        answers = result.answers
        approve_ans = answers.get("approve_entry", {})
        approve_prob = float(approve_ans.get("noul", 0.5))
        conv_ans = answers.get("conviction", {})
        conv_choice = str(conv_ans.get("choice") or "medium").lower()
        if conv_choice not in {"low", "medium", "high"}:
            conv_choice = "medium"
        conv_probs = conv_ans.get("probabilities") or {}
        p_low = float(conv_probs.get("low", 0.0))
        p_med = float(conv_probs.get("medium", 1.0 if not conv_probs else 0.0))
        p_high = float(conv_probs.get("high", 0.0))
        weighted_mult = round(0.5 * p_low + 1.0 * p_med + 1.5 * p_high, 2)
        weighted_mult = min(max(weighted_mult, 0.5), 1.5)

        veto_ans = answers.get("veto_code", {})
        veto_choice = str(veto_ans.get("choice") or "NONE")
        veto_conf = float(veto_ans.get("confidence", 0.0))

        approved = approve_prob >= 0.45 and (
            veto_choice == "NONE" or approve_prob >= 0.65
        )
        veto_codes = (
            []
            if approved
            else (
                [veto_choice]
                if veto_choice != "NONE" and veto_choice in veto_criteria
                else ["MARKET_DIVERGENCE"]
            )
        )
        status_kr = "승인" if approved else f"거부({','.join(veto_codes)})"
        rationale = (
            f"{result.model} 판정: {status_kr} "
            f"(승인확률 {approve_prob:.0%}, 확신도 {conv_choice} "
            f"비중 {weighted_mult:.2f}x, veto={veto_choice} {veto_conf:.0%})."
        )
        content = json.dumps(
            {
                "approved": approved,
                "conviction": conv_choice,
                "sizeMultiplier": weighted_mult,
                "rationale": rationale,
                "vetoCodes": veto_codes,
                "evidence": {
                    "model": result.model,
                    "approveProbability": round(approve_prob, 4),
                    "convictionProbabilities": {
                        "low": round(p_low, 4),
                        "medium": round(p_med, 4),
                        "high": round(p_high, 4),
                    },
                    "vetoChoice": veto_choice,
                    "vetoConfidence": round(veto_conf, 4),
                },
            },
            ensure_ascii=False,
        )
        return HermesAnalysis(
            content=content,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            total_tokens=result.total_tokens,
        )


class GeminiDecisionMomentumAnalyzer:
    """Zero-output-token Hunter candidate classifier powered by `gemini-decision-1`."""

    def __init__(self, client: GeminiDecisionClient) -> None:
        self._client = client

    def analyze(self, payload: dict[str, Any]) -> HermesAnalysis:
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("momentum decision requires candidates")
        questions: dict[str, dict[str, Any]] = {}
        symbols: list[str] = []
        for item in candidates:
            if not isinstance(item, Mapping):
                continue
            sym = str(item.get("symbol") or "").strip()
            if not sym or sym in symbols:
                continue
            symbols.append(sym)
            name = str(item.get("name") or sym)
            questions[f"v_{sym}"] = {
                "type": "choice",
                "instructions": (
                    f"Classify intraday momentum reclaim candidate {name} ({sym}). "
                    "Approve strong market-aligned reclaims with tight stop and healthy volume."
                ),
                "criteria": {
                    "approve": "Strong reclaim hold, healthy acceleration, favorable R:R.",
                    "watch": "Borderline strength or moderate volume; observe first.",
                    "reject": "Weak reclaim, excessive stop distance, or collapsing volume.",
                },
            }
        result = self._client.decide(
            input_text=json.dumps(payload, ensure_ascii=False, default=str),
            questions=questions,
        )
        decisions: list[dict[str, str]] = []
        for sym in symbols:
            ans = result.answers.get(f"v_{sym}", {})
            verdict = str(ans.get("choice") or "watch").lower()
            if verdict not in {"approve", "watch", "reject"}:
                verdict = "watch"
            conf = float(ans.get("confidence", 0.0))
            decisions.append(
                {
                    "symbol": sym,
                    "verdict": verdict,
                    "rationale": f"{result.model} 분류: {verdict} (확률 {conf:.0%}).",
                }
            )
        return HermesAnalysis(
            content=json.dumps({"decisions": decisions}, ensure_ascii=False),
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            total_tokens=result.total_tokens,
        )


def create_hermes_trade_advisor(
    *,
    api_key: str,
    base_url: str,
    audit: PaperLedgerStore,
    symbol_names: Mapping[str, str],
) -> HermesTradeAdvisor:
    fallback = build_analyzer_from_env(
        system_prompt=HERMES_TRADE_PROMPT,
        json_mode=True,
        timeout_seconds=90,
        max_tokens=1536,
        hermes_api_key=api_key,
        hermes_base_url=base_url,
    )
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if len(gemini_key) >= 16:
        decision_model = (
            os.environ.get("GEMINI_DECISION_MODEL", "").strip()
            or DEFAULT_GEMINI_DECISION_MODEL
        )
        analyzer: JsonAnalyzer = MultiProviderAnalyzer(
            (
                GeminiDecisionTradeAnalyzer(
                    GeminiDecisionClient(api_key=gemini_key, model=decision_model)
                ),
                fallback,
            )
        )
    else:
        analyzer = fallback
    return HermesTradeAdvisor(
        analyzer=analyzer,
        audit=audit,
        symbol_names=symbol_names,
    )


def review_momentum_shadow_once(
    *,
    api_key: str,
    base_url: str,
    audit: PaperLedgerStore,
    payload: Mapping[str, Any],
    symbol_names: Mapping[str, str],
) -> dict[str, Any]:
    session_date = str(payload.get("sessionDate") or "")
    rule_version = str(payload.get("ruleVersion") or "")
    selected = payload.get("selected")
    if not session_date or not rule_version:
        raise ValueError("momentum shadow identity is required")
    if not isinstance(selected, Sequence) or isinstance(selected, (str, bytes)):
        raise TypeError("momentum shadow selected candidates must be an array")
    candidates = [dict(item) for item in selected if isinstance(item, Mapping)]
    if not candidates:
        return {"status": "not-requested", "decisions": []}
    for run in audit.recent_automation_runs(
        limit=100, run_type="momentum-shadow-advice"
    ):
        details = run.get("details")
        if (
            run.get("status") == "succeeded"
            and isinstance(details, Mapping)
            and details.get("sessionDate") == session_date
            and details.get("ruleVersion") == rule_version
        ):
            return {**dict(details), "cacheHit": True}
    requested_symbols = [str(item.get("symbol") or "") for item in candidates]
    request_payload = {
        "sessionDate": session_date,
        "ruleVersion": rule_version,
        "strategyInput": False,
        "shadowOnly": True,
        "candidates": [
            {**item, "name": symbol_names.get(str(item.get("symbol") or ""))}
            for item in candidates
        ],
    }
    fallback = build_analyzer_from_env(
        system_prompt=HERMES_MOMENTUM_SHADOW_PROMPT,
        json_mode=True,
        timeout_seconds=90,
        max_tokens=1536,
        hermes_api_key=api_key,
        hermes_base_url=base_url,
    )
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if len(gemini_key) >= 16:
        decision_model = (
            os.environ.get("GEMINI_DECISION_MODEL", "").strip()
            or DEFAULT_GEMINI_DECISION_MODEL
        )
        analyzer: JsonAnalyzer = MultiProviderAnalyzer(
            (
                GeminiDecisionMomentumAnalyzer(
                    GeminiDecisionClient(api_key=gemini_key, model=decision_model)
                ),
                fallback,
            )
        )
    else:
        analyzer = fallback
    started_at = datetime.now(UTC)
    usage = HermesAnalysis(content="")
    try:
        usage = analyzer.analyze(request_payload)
        decisions = _parse_momentum_shadow_advice(
            usage.content, expected_symbols=requested_symbols
        )
        details: dict[str, Any] = {
            "sessionDate": session_date,
            "ruleVersion": rule_version,
            "strategyInput": False,
            "shadowOnly": True,
            "decisions": decisions,
        }
        run_id = audit.record_automation_run(
            run_type="momentum-shadow-advice",
            status="succeeded",
            stage="decision",
            started_at=started_at,
            finished_at=datetime.now(UTC),
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            details=details,
        )
        return {**details, "auditRunId": run_id, "cacheHit": False}
    except Exception as error:
        audit.record_automation_run(
            run_type="momentum-shadow-advice",
            status="failed",
            stage="hermes",
            started_at=started_at,
            finished_at=datetime.now(UTC),
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            error=str(error),
            details={
                "sessionDate": session_date,
                "ruleVersion": rule_version,
                "strategyInput": False,
                "shadowOnly": True,
                "symbols": requested_symbols,
            },
        )
        raise


def parse_hermes_trade_advice(
    content: str, *, signal_reason: str
) -> tuple[TradeAdvice, tuple[str, ...]]:
    return _parse_advice(content, signal_reason=signal_reason)


def _extract_json_object(content: str) -> str:
    normalized = content.strip()
    if normalized.startswith("```"):
        lines = normalized.splitlines()
        normalized = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:]).strip()
    if normalized.startswith("{") and normalized.endswith("}"):
        return normalized
    start = normalized.find("{")
    end = normalized.rfind("}")
    if start != -1 and end > start:
        return normalized[start : end + 1]
    return normalized


def _parse_advice(
    content: str, *, signal_reason: str
) -> tuple[TradeAdvice, tuple[str, ...]]:
    normalized = _extract_json_object(content)
    try:
        value: Any = json.loads(normalized)
    except json.JSONDecodeError as error:
        raise RuntimeError("Hermes trade response is not JSON") from error
    if not isinstance(value, dict) or not isinstance(value.get("approved"), bool):
        raise TypeError("Hermes trade response is missing approved")
    rationale = value.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        raise RuntimeError("Hermes trade response is missing rationale")
    veto_codes = value.get("vetoCodes", [])
    allowed_veto_codes = {
        "LIQUIDITY_TOO_THIN",
        "RECLAIM_LOST",
        "MARKET_DIVERGENCE",
        "DATA_MISSING",
        "EVENT_RISK",
    }
    if not isinstance(veto_codes, list) or not all(
        isinstance(code, str) and code in allowed_veto_codes for code in veto_codes
    ):
        raise ValueError("Hermes trade response contains invalid vetoCodes")
    unique_codes = tuple(dict.fromkeys(veto_codes))
    ignored_veto_codes: tuple[str, ...] = ()
    if signal_reason != HERMES_HUNTER_SIGNAL_REASON:
        ignored_veto_codes = tuple(
            code for code in unique_codes if code == "RECLAIM_LOST"
        )
        unique_codes = tuple(code for code in unique_codes if code != "RECLAIM_LOST")
    approved = value["approved"]
    if ignored_veto_codes and not unique_codes:
        approved = True
    evidence = value.get("evidence", {})
    if not isinstance(evidence, Mapping):
        raise TypeError("Hermes trade response evidence must be an object")
    raw_conviction = str(value.get("conviction") or "medium").strip().lower()
    conviction = (
        raw_conviction if raw_conviction in {"low", "medium", "high"} else "medium"
    )
    size_multiplier = _parse_size_multiplier(value.get("sizeMultiplier"))
    return (
        TradeAdvice(
            approved=approved,
            rationale=rationale.strip()[:1000],
            veto_codes=unique_codes,
            evidence=dict(evidence),
            conviction=conviction,
            size_multiplier=size_multiplier,
        ),
        ignored_veto_codes,
    )


def _parse_size_multiplier(raw: object) -> Decimal:
    if raw is None or isinstance(raw, bool):
        return Decimal("1.0")
    try:
        parsed = Decimal(str(raw))
    except InvalidOperation:
        return Decimal("1.0")
    if not parsed.is_finite():
        return Decimal("1.0")
    return min(max(parsed, Decimal("0.5")), Decimal("1.5"))


def _parse_momentum_shadow_advice(
    content: str, *, expected_symbols: Sequence[str]
) -> list[dict[str, str]]:
    normalized = content.strip()
    if normalized.startswith("```"):
        lines = normalized.splitlines()
        normalized = "\n".join(lines[1:-1]).strip()
    try:
        value: Any = json.loads(normalized)
    except json.JSONDecodeError as error:
        raise RuntimeError("Hermes momentum response is not JSON") from error
    rows = value.get("decisions") if isinstance(value, Mapping) else None
    if not isinstance(rows, list):
        raise TypeError("Hermes momentum response is missing decisions")
    expected = list(dict.fromkeys(expected_symbols))
    parsed: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise TypeError("Hermes momentum decision must be an object")
        symbol = str(row.get("symbol") or "")
        verdict = str(row.get("verdict") or "").lower()
        rationale = str(row.get("rationale") or "").strip()
        if symbol not in expected or symbol in parsed:
            raise ValueError("Hermes momentum decision symbol is invalid")
        if verdict not in {"approve", "watch", "reject"} or not rationale:
            raise ValueError("Hermes momentum decision content is invalid")
        parsed[symbol] = {
            "symbol": symbol,
            "verdict": verdict,
            "rationale": rationale[:1000],
        }
    if set(parsed) != set(expected):
        raise ValueError("Hermes momentum decisions are incomplete")
    return [parsed[symbol] for symbol in expected]
