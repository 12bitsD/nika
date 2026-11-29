"""Multi-provider routing, automatic fallback chain, and token/cost accounting.

Spec / Ownership:
- Wraps nextloop ModelProvider (including complete_with_preview token deltas)
  without modifying nextloop core.
- Resolves model alias per specialist, retries retryable ProviderErrors across
  a cycle-safe fallback chain, and emits usage records + daily budget alerts.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from nextloop import (
    AnthropicProvider,
    CandidateRequest,
    ModelProvider,
    ModelResponse,
    ModelUsage,
    OpenAIProvider,
    ProviderError,
)

from .config import DEFAULT_MODEL_ALIAS, ModelEntry, NikaConfig, ProviderEntry


@dataclass(frozen=True)
class UsageEvent:
    """Recorded token usage and estimated USD cost for one model completion."""

    specialist: str
    provider_name: str
    model_id: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    est_cost_usd: float


UsageRecorder = Callable[[UsageEvent], Awaitable[float]]
BudgetAlertCallback = Callable[[float, float], Awaitable[None]]
ProviderFactory = Callable[[ProviderEntry, ModelEntry, str], ModelProvider]


def _default_provider_factory(
    entry: ProviderEntry, model: ModelEntry, api_key: str
) -> ModelProvider:
    if entry.protocol == "anthropic":
        return AnthropicProvider(
            model_id=model.model_id,
            base_url=entry.base_url,
            api_key=api_key,
            timeout_seconds=entry.timeout_seconds,
        )
    return OpenAIProvider(
        model_id=model.model_id,
        base_url=entry.base_url,
        api_key=api_key,
        timeout_seconds=entry.timeout_seconds,
    )


def estimate_cost_usd(model: ModelEntry, usage: ModelUsage | None) -> float:
    """Estimate completion USD cost from configured per-1M token rates."""
    if usage is None:
        return 0.0
    inp = usage.input_tokens or 0
    out = usage.output_tokens or 0
    cost = (
        (inp / 1_000_000.0) * model.input_cost_per_1m
        + (out / 1_000_000.0) * model.output_cost_per_1m
    )
    return round(cost, 6)


def configured_model_alias(config: NikaConfig, specialist: str) -> str:
    route = config.specialists.get(specialist)
    if route is not None and route.model in config.models:
        return route.model
    main_route = config.specialists.get("main")
    if main_route is not None and main_route.model in config.models:
        return main_route.model
    if DEFAULT_MODEL_ALIAS in config.models:
        return DEFAULT_MODEL_ALIAS
    return next(iter(config.models), DEFAULT_MODEL_ALIAS)


class RoutingModelProvider:
    """Role-aware ModelProvider with cycle-safe fallback and usage accounting."""

    def __init__(
        self,
        *,
        models: Mapping[str, ModelEntry],
        backends: Mapping[str, ModelProvider],
        specialist: str = "main",
        model_alias: str = DEFAULT_MODEL_ALIAS,
        usage_recorder: UsageRecorder | None = None,
        daily_warn_usd: float = 0.0,
        budget_alert: BudgetAlertCallback | None = None,
    ) -> None:
        self._models = dict(models)
        self._backends = dict(backends)
        self._specialist = specialist
        self._model_alias = model_alias
        self._usage_recorder = usage_recorder
        self._daily_warn_usd = daily_warn_usd
        self._budget_alert = budget_alert
        self._alerted_day: list[str] = [""]

    @classmethod
    def from_config(
        cls,
        config: NikaConfig,
        env: Mapping[str, str],
        *,
        specialist: str = "main",
        usage_recorder: UsageRecorder | None = None,
        budget_alert: BudgetAlertCallback | None = None,
        factory: ProviderFactory = _default_provider_factory,
    ) -> RoutingModelProvider:
        """Build a RoutingModelProvider for one specialist from NikaConfig."""
        backends: dict[str, ModelProvider] = {}
        for alias, m_entry in config.models.items():
            p_entry = config.providers.get(m_entry.provider)
            if p_entry is None:
                continue
            api_key = env.get(p_entry.api_key_env, "").strip()
            if not api_key:
                continue
            backends[alias] = factory(p_entry, m_entry, api_key)
        alias = configured_model_alias(config, specialist)
        return cls(
            models=config.models,
            backends=backends,
            specialist=specialist,
            model_alias=alias,
            usage_recorder=usage_recorder,
            daily_warn_usd=config.budget.daily_warn_usd,
            budget_alert=budget_alert,
        )

    def for_specialist(
        self, specialist: str, model_alias: str
    ) -> RoutingModelProvider:
        """Reuse this provider graph with another specialist's model route."""
        cloned = RoutingModelProvider(
            models=self._models,
            backends=self._backends,
            specialist=specialist,
            model_alias=model_alias,
            usage_recorder=self._usage_recorder,
            daily_warn_usd=self._daily_warn_usd,
            budget_alert=self._budget_alert,
        )
        cloned._alerted_day = self._alerted_day
        return cloned

    def has_usable_backend(self) -> bool:
        """Return whether this specialist has a callable model/backend chain."""
        return bool(self._fallback_chain())

    async def close(self) -> None:
        """Close each distinct backend client owned by this provider graph."""
        seen: set[int] = set()
        for backend in self._backends.values():
            if id(backend) in seen:
                continue
            seen.add(id(backend))
            close_fn = getattr(backend, "close", None)
            if close_fn is None:
                close_fn = getattr(backend, "aclose", None)
            if close_fn is None:
                continue
            result = close_fn()
            if inspect.isawaitable(result):
                await result

    def _fallback_chain(self) -> list[tuple[str, ModelEntry, ModelProvider]]:
        chain: list[tuple[str, ModelEntry, ModelProvider]] = []
        seen: set[str] = set()
        alias = self._model_alias
        while alias and alias not in seen:
            seen.add(alias)
            model = self._models.get(alias)
            backend = self._backends.get(alias)
            if model is None:
                break
            if backend is not None:
                chain.append((alias, model, backend))
            alias = model.fallback
        return chain

    async def _record_usage(
        self, model: ModelEntry, response: ModelResponse
    ) -> None:
        if self._usage_recorder is None or response.usage is None:
            return
        usage = response.usage
        ev = UsageEvent(
            specialist=self._specialist,
            provider_name=model.provider,
            model_id=model.model_id,
            input_tokens=usage.input_tokens or 0,
            output_tokens=usage.output_tokens or 0,
            cached_tokens=usage.cached_input_tokens or 0,
            est_cost_usd=estimate_cost_usd(model, usage),
        )
        daily_total = await self._usage_recorder(ev)
        today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
        if (
            self._budget_alert is not None
            and self._daily_warn_usd > 0
            and daily_total >= self._daily_warn_usd
            and self._alerted_day[0] != today_utc
        ):
            self._alerted_day[0] = today_utc
            await self._budget_alert(daily_total, self._daily_warn_usd)

    async def _invoke(
        self,
        backend: ModelProvider,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        if emit is not None and hasattr(backend, "complete_with_preview"):
            preview_fn = backend.complete_with_preview
            res: ModelResponse = await preview_fn(
                request, attempt=attempt, cancel=cancel, emit=emit
            )
            return res
        return await backend.complete(request, attempt=attempt, cancel=cancel)

    async def _run_with_fallback(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        chain = self._fallback_chain()
        if not chain:
            raise ProviderError(
                f"No configured provider for model alias '{self._model_alias}'"
            )
        last_err: ProviderError | None = None
        for idx, (_, model, backend) in enumerate(chain):
            try:
                resp = await self._invoke(
                    backend,
                    request,
                    attempt=attempt,
                    cancel=cancel,
                    emit=emit,
                )
                await self._record_usage(model, resp)
                return resp
            except ProviderError as exc:
                last_err = exc
                has_next = idx + 1 < len(chain)
                if not exc.retryable or exc.partial_output or not has_next:
                    raise
        assert last_err is not None
        raise last_err

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        return await self._run_with_fallback(
            request, attempt=attempt, cancel=cancel, emit=None
        )

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None],
    ) -> ModelResponse:
        return await self._run_with_fallback(
            request, attempt=attempt, cancel=cancel, emit=emit
        )
