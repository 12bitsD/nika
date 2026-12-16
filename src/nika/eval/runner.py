"""Live LLM provider builder, groundedness judge, and bounded eval runner.

Spec / Ownership:
- Owns provider config loading (env vars > local JSON file), strict delivery
  judge parsing, transient infra-error classification, and bounded retries.
- Separates transport/provider errors (retryable INFRA_ERROR vs FAILED) from
  test assertion failures without silently swallowing unrelated harness bugs.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx
from nextloop import (
    CandidateRequest,
    Message,
    ModelProvider,
    ProviderError,
)

from nika.config import DEFAULT_EVAL_MAX_TOKENS as DEFAULT_EVAL_MAX_TOKENS
from nika.config import DEFAULT_EVAL_MODEL as DEFAULT_EVAL_MODEL
from nika.config import DEFAULT_EVAL_TIMEOUT as DEFAULT_EVAL_TIMEOUT
from nika.models.models import LiveProviderSettings as LiveProviderSettings
from nika.models.models import build_http_client as build_http_client
from nika.models.models import build_openai_provider as build_openai_provider
from nika.models.models import load_provider_settings as load_provider_settings


class EvalOutcomeKind(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    INFRA_ERROR = "infra_error"


@dataclass(frozen=True)
class JudgeVerdict:
    passed: bool
    reason: str


@dataclass(frozen=True)
class JudgeInput:
    query: str
    evidence: str
    delivered_text: str
    rubric: str = ""


@dataclass(frozen=True)
class EvalCaseResult:
    feature: str
    case_id: str
    outcome: EvalOutcomeKind
    detail: str


def _is_transient_status(status_code: int) -> bool:
    return status_code in (408, 429) or 500 <= status_code <= 599


def classify_provider_exception(
    exc: ProviderError | httpx.HTTPError | TimeoutError,
) -> EvalOutcomeKind:
    """Classify provider/transport errors into retryable INFRA_ERROR vs FAILED."""
    if isinstance(exc, ProviderError):
        code_num = int(exc.code) if exc.code and exc.code.isdigit() else 0
        if exc.retryable and code_num != 409:
            return EvalOutcomeKind.INFRA_ERROR
        if _is_transient_status(code_num):
            return EvalOutcomeKind.INFRA_ERROR
        return EvalOutcomeKind.FAILED
    if isinstance(exc, httpx.HTTPStatusError):
        if _is_transient_status(exc.response.status_code):
            return EvalOutcomeKind.INFRA_ERROR
        return EvalOutcomeKind.FAILED
    if isinstance(exc, (httpx.TransportError, TimeoutError)):
        return EvalOutcomeKind.INFRA_ERROR
    return EvalOutcomeKind.FAILED


def _extract_json_dict(cleaned: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    verdicts: list[dict[str, Any]] = []
    offset = 0
    while True:
        start = cleaned.find("{", offset)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(cleaned[start:])
        except json.JSONDecodeError:
            offset = start + 1
            continue
        if isinstance(obj, dict) and "grounded" in obj:
            verdicts.append(obj)
        offset = start + end
    if len(verdicts) > 1:
        raise ValueError("multiple verdict objects")
    return verdicts[0] if verdicts else None


def parse_judge_verdict(raw_text: str, rubric: str = "") -> JudgeVerdict:
    """Parse strict JSON verdict from delivery judge output."""
    cleaned = raw_text.strip()
    try:
        data = _extract_json_dict(cleaned)
    except ValueError as exc:
        return JudgeVerdict(passed=False, reason=str(exc))
    if data is None:
        snippet = cleaned[:100]
        return JudgeVerdict(passed=False, reason=f"invalid JSON: {snippet}")
    grounded = data.get("grounded") is True
    concise = data.get("concise") is True
    rubric_ok = (
        data.get("rubric_ok") is True
        if rubric.strip()
        else data.get("rubric_ok", True) is True
    )
    reason = str(data.get("reason", ""))
    passed = grounded and concise and rubric_ok
    return JudgeVerdict(passed=passed, reason=reason)


async def judge_delivery(
    provider: ModelProvider, item: JudgeInput
) -> JudgeVerdict:
    """Ask a blind LLM judge to grade groundedness, conciseness, and rubric."""
    system = (
        "You are a strict delivery evaluator. Inspect ONLY user query, "
        "tool evidence, and delivered reply. Return ONLY JSON: "
        '{"grounded": bool, "concise": bool, "rubric_ok": bool, '
        '"reason": "short"}. grounded=false if ANY claim, ID, SHA, or status '
        "in delivered_text lacks tool evidence. concise=false if reply uses "
        "filler preamble or bloated boilerplate."
    )
    user_msg = (
        f"USER_QUERY:\n{item.query}\n\n"
        f"TOOL_EVIDENCE:\n{item.evidence}\n\n"
        f"DELIVERED_TEXT:\n{item.delivered_text}\n\n"
        f"EXTRA_RUBRIC:\n{item.rubric or 'None'}"
    )
    resp = await provider.complete(
        CandidateRequest(
            session_id="eval_judge",
            turn=1,
            step=1,
            messages=(
                Message(role="system", content=system),
                Message(role="user", content=user_msg),
            ),
            tools=(),
        ),
        attempt=1,
        cancel=asyncio.Event(),
    )
    return parse_judge_verdict(resp.content, rubric=item.rubric)


async def _run_once(
    feature: str,
    case_id: str,
    fn: Callable[[], Awaitable[tuple[bool, str]]],
) -> EvalCaseResult:
    """Execute one eval case, separating provider failures from case failures."""
    try:
        ok, detail = await fn()
    except (ProviderError, httpx.HTTPError, TimeoutError) as exc:
        kind = classify_provider_exception(exc)
        return EvalCaseResult(
            feature, case_id, kind, f"{type(exc).__name__}: {exc}"
        )
    except (AssertionError, RuntimeError, ValueError) as exc:
        return EvalCaseResult(
            feature,
            case_id,
            EvalOutcomeKind.FAILED,
            f"{type(exc).__name__}: {exc}",
        )
    kind = EvalOutcomeKind.PASSED if ok else EvalOutcomeKind.FAILED
    return EvalCaseResult(feature, case_id, kind, detail)


async def run_case_with_retry(
    feature: str,
    case_id: str,
    fn: Callable[[], Awaitable[tuple[bool, str]]],
    max_attempts: int = 4,
) -> EvalCaseResult:
    """Retry a single case only on transient INFRA_ERROR outcomes."""
    result = await _run_once(feature, case_id, fn)
    attempt = 1
    while (
        result.outcome == EvalOutcomeKind.INFRA_ERROR and attempt < max_attempts
    ):
        await asyncio.sleep(0.8 * attempt)
        attempt += 1
        result = await _run_once(feature, case_id, fn)
    print(
        f"[{result.outcome.value.upper()}] {result.feature}/{result.case_id}: "
        f"{result.detail}",
        flush=True,
    )
    return result


async def run_cases_bounded(
    specs: Sequence[tuple[str, str, Callable[[], Awaitable[tuple[bool, str]]]]],
    concurrency: int = 4,
) -> list[EvalCaseResult]:
    """Run eval cases with bounded concurrency and preserve input order."""
    sem = asyncio.Semaphore(concurrency)

    async def _guarded(
        feat: str, cid: str, fn: Callable[[], Awaitable[tuple[bool, str]]]
    ) -> EvalCaseResult:
        async with sem:
            return await run_case_with_retry(feat, cid, fn)

    return list(
        await asyncio.gather(*(_guarded(f, c, fn) for f, c, fn in specs))
    )
