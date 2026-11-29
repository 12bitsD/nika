"""Compatibility re-exports for the legacy ``nika.eval_runner`` path.

The implementation lives in :mod:`nika.eval.runner`; this shim keeps the CLI
and Wave 1 tests working without duplicating the eval runner.
"""

from .eval.runner import (
    DEFAULT_EVAL_MODEL,
    DEFAULT_EVAL_TIMEOUT,
    EvalCaseResult,
    EvalOutcomeKind,
    JudgeInput,
    JudgeVerdict,
    LiveProviderSettings,
    build_http_client,
    build_openai_provider,
    classify_provider_exception,
    judge_delivery,
    load_provider_settings,
    parse_judge_verdict,
    run_case_with_retry,
    run_cases_bounded,
)

__all__ = [
    "DEFAULT_EVAL_MODEL",
    "DEFAULT_EVAL_TIMEOUT",
    "EvalCaseResult",
    "EvalOutcomeKind",
    "JudgeInput",
    "JudgeVerdict",
    "LiveProviderSettings",
    "build_http_client",
    "build_openai_provider",
    "classify_provider_exception",
    "judge_delivery",
    "load_provider_settings",
    "parse_judge_verdict",
    "run_case_with_retry",
    "run_cases_bounded",
]
