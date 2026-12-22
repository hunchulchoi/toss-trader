from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .automation import HermesAnalysis

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"
DEFAULT_ANTHROPIC_FAST_MODEL = "claude-haiku-5-5"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_GEMINI_PRO_MODEL = "gemini-4-neon"
DEFAULT_GEMINI_DECISION_MODEL = "gemini-decision-1"
MAX_PAYLOAD_CHARS = 65_536


class JsonAnalyzer(Protocol):
    def analyze(self, cycle: dict[str, Any]) -> HermesAnalysis: ...


@dataclass(frozen=True, slots=True)
class LlmResult:
    content: str
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def to_hermes_analysis(self) -> HermesAnalysis:
        return HermesAnalysis(
            content=self.content,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            total_tokens=self.total_tokens,
        )


class AnthropicAnalyzer:
    """Direct Anthropic Messages API client using stdlib urllib."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_ANTHROPIC_MODEL,
        system_prompt: str,
        base_url: str = DEFAULT_ANTHROPIC_BASE_URL,
        timeout_seconds: int = 90,
        max_tokens: int = 1024,
        temperature: float | None = None,
        json_mode: bool = False,
    ) -> None:
        if not api_key or len(api_key.strip()) < 16:
            raise ValueError("ANTHROPIC_API_KEY must be provided")
        self._api_key = api_key.strip()
        self._model = model
        self._system_prompt = system_prompt
        self._url = f"{base_url.rstrip('/')}/v1/messages"
        self._timeout_seconds = timeout_seconds
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._json_mode = json_mode

    @property
    def provider(self) -> str:
        return "anthropic"

    @property
    def model(self) -> str:
        return self._model

    def analyze(self, cycle: dict[str, Any]) -> HermesAnalysis:
        return self.complete(
            json.dumps(cycle, ensure_ascii=False, default=str)[:MAX_PAYLOAD_CHARS]
        ).to_hermes_analysis()

    def complete(self, user_content: str) -> LlmResult:
        body: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": self._system_prompt,
            "messages": [{"role": "user", "content": user_content}],
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        request = urllib.request.Request(
            self._url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "x-api-key": self._api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._timeout_seconds
            ) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise RuntimeError(
                f"Anthropic API request failed (HTTP {error.code})"
            ) from error
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError("Anthropic API request failed") from error
        return _parse_anthropic_response(payload, model=self._model)


class GeminiAnalyzer:
    """Direct Google Gemini generateContent API client using stdlib urllib."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_GEMINI_MODEL,
        system_prompt: str,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        timeout_seconds: int = 90,
        max_tokens: int = 1024,
        temperature: float = 0.2,
        json_mode: bool = False,
        thinking_level: str | None = None,
    ) -> None:
        if not api_key or len(api_key.strip()) < 16:
            raise ValueError("GEMINI_API_KEY must be provided")
        if thinking_level is not None and thinking_level not in {
            "low",
            "medium",
            "high",
        }:
            raise ValueError("thinking_level must be low, medium, or high")
        self._api_key = api_key.strip()
        self._model = model
        self._system_prompt = system_prompt
        self._url = (
            f"{base_url.rstrip('/')}/v1beta/models/{model}:generateContent"
        )
        self._timeout_seconds = timeout_seconds
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._json_mode = json_mode
        self._thinking_level = thinking_level

    @property
    def provider(self) -> str:
        return "gemini"

    @property
    def model(self) -> str:
        return self._model

    def analyze(self, cycle: dict[str, Any]) -> HermesAnalysis:
        return self.complete(
            json.dumps(cycle, ensure_ascii=False, default=str)[:MAX_PAYLOAD_CHARS]
        ).to_hermes_analysis()

    def complete(self, user_content: str) -> LlmResult:
        generation_config: dict[str, Any] = {
            "temperature": self._temperature,
            "maxOutputTokens": self._max_tokens,
        }
        if self._json_mode:
            generation_config["responseMimeType"] = "application/json"
        if self._thinking_level is not None:
            # Thought tokens count against maxOutputTokens. Without a cap a
            # long prompt can spend the whole budget thinking and return no
            # text (finishReason MAX_TOKENS).
            generation_config["thinkingConfig"] = {
                "thinkingLevel": self._thinking_level
            }
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": self._system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_content}]}],
            "generationConfig": generation_config,
        }
        request = urllib.request.Request(
            self._url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "x-goog-api-key": self._api_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._timeout_seconds
            ) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise RuntimeError(
                f"Gemini API request failed (HTTP {error.code})"
            ) from error
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError("Gemini API request failed") from error
        return _parse_gemini_response(payload, model=self._model)


@dataclass(frozen=True, slots=True)
class DecisionResult:
    answers: Mapping[str, Mapping[str, Any]]
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class GeminiDecisionClient:
    """Direct client for Gemini Decisions API (`POST /v1beta/decisions`).

    Zero output tokens, single prefill pass, calibrated probabilities.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_GEMINI_DECISION_MODEL,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        timeout_seconds: int = 30,
    ) -> None:
        if not api_key or len(api_key.strip()) < 16:
            raise ValueError("GEMINI_API_KEY must be provided")
        self._api_key = api_key.strip()
        self._model = model
        self._url = f"{base_url.rstrip('/')}/v1beta/decisions"
        self._timeout_seconds = timeout_seconds

    @property
    def model(self) -> str:
        return self._model

    def decide(
        self,
        *,
        input_text: str,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> DecisionResult:
        body = {
            "model": self._model,
            "input": input_text[:MAX_PAYLOAD_CHARS],
            "questions": dict(questions),
        }
        request = urllib.request.Request(
            self._url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "x-goog-api-key": self._api_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._timeout_seconds
            ) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise RuntimeError(
                f"Gemini Decisions API request failed (HTTP {error.code})"
            ) from error
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError("Gemini Decisions API request failed") from error
        if not isinstance(payload, Mapping):
            raise TypeError("Gemini Decisions API response is not an object")
        answers = payload.get("answers")
        if not isinstance(answers, Mapping) or not answers:
            raise RuntimeError("Gemini Decisions API response is missing answers")
        usage = payload.get("usage")
        usage = usage if isinstance(usage, Mapping) else {}
        prompt_tokens = _non_neg_int(usage.get("total_input_tokens"))
        completion_tokens = _non_neg_int(usage.get("total_output_tokens"))
        total_tokens = max(
            _non_neg_int(usage.get("total_tokens")),
            prompt_tokens + completion_tokens,
        )
        return DecisionResult(
            answers=answers,
            model=self._model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )


class MultiProviderAnalyzer:
    """Tries configured analyzers in order, falling back cleanly on error."""

    def __init__(self, analyzers: Sequence[JsonAnalyzer]) -> None:
        items = tuple(analyzers)
        if not items:
            raise ValueError("at least one LLM analyzer is required")
        self._analyzers = items

    def analyze(self, cycle: dict[str, Any]) -> HermesAnalysis:
        last_error: Exception | None = None
        for analyzer in self._analyzers:
            try:
                return analyzer.analyze(cycle)
            except Exception as error:  # noqa: BLE001 - intentional provider fallback
                last_error = error
        assert last_error is not None
        raise last_error


def build_analyzer_from_env(
    *,
    system_prompt: str,
    env: Mapping[str, str] | None = None,
    prefer_fast: bool = False,
    json_mode: bool = False,
    timeout_seconds: int = 90,
    max_tokens: int = 1024,
    hermes_api_key: str | None = None,
    hermes_base_url: str | None = None,
) -> JsonAnalyzer:
    """Build primary+fallback analyzer from Infisical env keys.

    Priority:
      1. Direct Anthropic (`ANTHROPIC_API_KEY`)
      2. Direct Gemini (`GEMINI_API_KEY`)
      3. Legacy Hermes gateway (`HERMES_API_KEY` / explicit `hermes_api_key`)
    """
    source = env if env is not None else os.environ
    analyzers: list[JsonAnalyzer] = []

    anthropic_key = source.get("ANTHROPIC_API_KEY", "").strip()
    if len(anthropic_key) >= 16:
        default_model = (
            DEFAULT_ANTHROPIC_FAST_MODEL if prefer_fast else DEFAULT_ANTHROPIC_MODEL
        )
        model = source.get("ANTHROPIC_MODEL", "").strip() or default_model
        analyzers.append(
            AnthropicAnalyzer(
                api_key=anthropic_key,
                model=model,
                system_prompt=system_prompt,
                timeout_seconds=timeout_seconds,
                max_tokens=max_tokens,
                json_mode=json_mode,
            )
        )

    gemini_key = source.get("GEMINI_API_KEY", "").strip()
    if len(gemini_key) >= 16:
        model = source.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
        analyzers.append(
            GeminiAnalyzer(
                api_key=gemini_key,
                model=model,
                system_prompt=system_prompt,
                timeout_seconds=timeout_seconds,
                max_tokens=max_tokens,
                json_mode=json_mode,
            )
        )

    gateway_key = (
        hermes_api_key
        if hermes_api_key is not None
        else source.get("HERMES_API_KEY", "")
    ).strip()
    if len(gateway_key) >= 16:
        from .automation import HermesAnalyzer

        analyzers.append(
            HermesAnalyzer(
                api_key=gateway_key,
                base_url=(
                    hermes_base_url
                    or source.get("HERMES_API_BASE_URL", "http://hermes-analysis:8642")
                ),
                timeout_seconds=timeout_seconds,
                system_prompt=system_prompt,
            )
        )

    if not analyzers:
        raise ValueError(
            "at least one of ANTHROPIC_API_KEY, GEMINI_API_KEY, or HERMES_API_KEY is required"
        )
    if len(analyzers) == 1:
        return analyzers[0]
    return MultiProviderAnalyzer(analyzers)


def _parse_anthropic_response(payload: object, *, model: str) -> LlmResult:
    if not isinstance(payload, Mapping):
        raise TypeError("Anthropic API response is not an object")
    blocks = payload.get("content")
    if not isinstance(blocks, list) or not blocks:
        raise RuntimeError("Anthropic API response is missing content")
    parts = [
        str(block.get("text", ""))
        for block in blocks
        if isinstance(block, Mapping) and block.get("type") == "text"
    ]
    text = "\n".join(part for part in parts if part.strip()).strip()
    if not text:
        raise RuntimeError("Anthropic API response contained no text")
    usage = payload.get("usage")
    usage = usage if isinstance(usage, Mapping) else {}
    prompt_tokens = _non_neg_int(usage.get("input_tokens"))
    completion_tokens = _non_neg_int(usage.get("output_tokens"))
    cache_read = _non_neg_int(usage.get("cache_read_input_tokens"))
    cache_write = _non_neg_int(usage.get("cache_creation_input_tokens"))
    return LlmResult(
        content=text,
        provider="anthropic",
        model=str(payload.get("model") or model),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def _parse_gemini_response(payload: object, *, model: str) -> LlmResult:
    if not isinstance(payload, Mapping):
        raise TypeError("Gemini API response is not an object")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise RuntimeError("Gemini API response is missing candidates")
    first = candidates[0]
    content = first.get("content") if isinstance(first, Mapping) else None
    parts = content.get("parts") if isinstance(content, Mapping) else None
    finish_reason = _gemini_finish_reason(first)
    if not isinstance(parts, list):
        if finish_reason is not None:
            raise RuntimeError(
                f"Gemini API response contained no text (finishReason={finish_reason})"
            )
        raise TypeError("Gemini API response is missing content parts")
    texts = [
        str(part.get("text", ""))
        for part in parts
        if isinstance(part, Mapping)
        and part.get("text")
        and not part.get("thought")
    ]
    text = "\n".join(item for item in texts if item.strip()).strip()
    if not text:
        suffix = f" (finishReason={finish_reason})" if finish_reason else ""
        raise RuntimeError(f"Gemini API response contained no text{suffix}")
    usage = payload.get("usageMetadata")
    usage = usage if isinstance(usage, Mapping) else {}
    prompt_tokens = _non_neg_int(usage.get("promptTokenCount"))
    completion_tokens = _non_neg_int(usage.get("candidatesTokenCount"))
    total_tokens = max(
        _non_neg_int(usage.get("totalTokenCount")),
        prompt_tokens + completion_tokens,
    )
    cache_read = _non_neg_int(usage.get("cachedContentTokenCount"))
    return LlmResult(
        content=text,
        provider="gemini",
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cache_read_tokens=cache_read,
    )


def _gemini_finish_reason(candidate: object) -> str | None:
    raw = candidate.get("finishReason") if isinstance(candidate, Mapping) else None
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Z_]{1,40}", raw):
        return None
    return raw


def _non_neg_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value
