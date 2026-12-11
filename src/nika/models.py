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
import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from nextloop import (
    AnthropicProvider,
    CandidateRequest,
    ModelProvider,
    ModelResponse,
    ModelUsage,
    OpenAIProvider,
    ProviderError,
)

from .config import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MODEL_ALIAS,
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    default_max_output_tokens,
)
from .model_catalog import (
    DEFAULT_CONTEXT_WINDOW,
    CatalogEntry,
    ModelCatalogStore,
    validate_catalog_entry,
)
from .model_routes import ModelRouteStore

USAGE_LINEAGE: ContextVar[tuple[str, str, str]] = ContextVar(
    "nika_usage_lineage", default=("", "", "")
)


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
    thread_key: str = ""
    task_id: str = ""
    watch_id: str = ""


UsageRecorder = Callable[[UsageEvent], Awaitable[float]]
BudgetAlertCallback = Callable[[float, float], Awaitable[None]]
ProviderFactory = Callable[[ProviderEntry, ModelEntry, str], ModelProvider]
RemoteModelFetcher = Callable[[ProviderEntry, str], Awaitable[list[str]]]


def _default_provider_factory(
    entry: ProviderEntry, model: ModelEntry, api_key: str
) -> ModelProvider:
    cap = model.max_output_tokens or default_max_output_tokens(
        model.context_window
    )
    params = {"max_tokens": cap, **entry.parameters}
    if entry.protocol == "anthropic":
        return AnthropicProvider(
            model_id=model.model_id,
            base_url=entry.base_url,
            api_key=api_key,
            default_parameters=params,
            timeout_seconds=entry.timeout_seconds,
        )
    return OpenAIProvider(
        model_id=model.model_id,
        base_url=entry.base_url,
        api_key=api_key,
        default_parameters=params,
        timeout_seconds=entry.timeout_seconds,
    )


async def _default_remote_fetcher(
    entry: ProviderEntry,
    api_key: str,
    *,
    client_factory: Callable[..., httpx.AsyncClient] = httpx.AsyncClient,
) -> list[str]:
    """List live model IDs from an OpenAI-compatible `{base_url}/models`."""
    url = entry.base_url.rstrip("/") + "/models"
    async with client_factory(timeout=10.0) as client:
        resp = await client.get(
            url, headers={"Authorization": f"Bearer {api_key}"}
        )
    if resp.status_code >= 400:
        raise ValueError(
            f"gateway /models returned HTTP {resp.status_code}"
        )
    data = resp.json().get("data", [])
    if not isinstance(data, list):
        return []
    return sorted(
        {
            str(m["id"]).strip()
            for m in data
            if isinstance(m, Mapping) and m.get("id")
        }
    )


def _build_backend(
    entry: ProviderEntry,
    model: ModelEntry,
    api_key: str,
    factory: ProviderFactory,
) -> ModelProvider:
    backend = factory(entry, model, api_key)
    if not model.vision:
        return backend
    raw_params = getattr(backend, "default_parameters", None)
    params = dict(raw_params) if isinstance(raw_params, Mapping) else None
    return VisionModelProvider(
        backend,
        vision=True,
        protocol=entry.protocol,
        base_url=entry.base_url,
        api_key=api_key,
        model_id=model.model_id,
        default_parameters=params,
    )


async def _close_one_backend(backend: ModelProvider) -> None:
    close_fn = getattr(backend, "close", None) or getattr(
        backend, "aclose", None
    )
    if close_fn is None:
        return
    result = close_fn()
    if inspect.isawaitable(result):
        await result


@dataclass
class _GraphState:
    """Shared model/backend registry across all specialist clones."""

    models: dict[str, ModelEntry]
    backends: dict[str, ModelProvider]
    providers: dict[str, ProviderEntry] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    factory: ProviderFactory = _default_provider_factory
    catalog_store: ModelCatalogStore | None = None
    remote_fetcher: RemoteModelFetcher = _default_remote_fetcher
    default_alias: str = DEFAULT_MODEL_ALIAS
    base_default: str = DEFAULT_MODEL_ALIAS
    learned_output_limits: dict[tuple[str, str], tuple[str, int]] = (
        field(default_factory=dict)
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


def overlay_backend_params(
    backend: ModelProvider,
    extra: Mapping[str, Any],
) -> ModelProvider:
    """Clone an OpenAI backend (including vision wrapper) with merged params."""
    if not extra:
        return backend
    if isinstance(backend, VisionModelProvider):
        inner = overlay_backend_params(backend._inner, extra)
        if inner is backend._inner:
            return backend
        return VisionModelProvider(
            inner,
            vision=backend._vision,
            protocol=backend._protocol,
            base_url=backend._base_url,
            api_key=backend._api_key,
            model_id=backend._model_id,
            http=backend._http,
            default_parameters={**backend.default_parameters, **extra},
        )
    if isinstance(backend, AnthropicProvider):
        cloned_ant = AnthropicProvider(
            model_id=backend.model_id,
            base_url=backend.base_url,
            api_key=backend.api_key,
            default_parameters={**backend.default_parameters, **extra},
            timeout_seconds=backend.timeout_seconds,
            http_client=backend.http_client,
        )
        return cloned_ant
    if not isinstance(backend, OpenAIProvider):
        return backend
    merged = {**backend.default_parameters, **extra}
    cloned_oai = OpenAIProvider(
        model_id=backend.model_id,
        base_url=backend.base_url,
        api_key=backend.api_key,
        default_parameters=merged,
        timeout_seconds=backend.timeout_seconds,
        http_client=backend.http_client,
    )
    return cloned_oai



_TOKEN_PARAM_KEYS = ("max_tokens", "max_completion_tokens")
_TOKEN_400_HINTS = (
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "completion tokens",
    "completion token",
    "output tokens",
    "output token",
)
_PROMPT_TOO_LONG_HINTS = (
    "messages resulted in",
    "prompt is too long",
    "input is too long",
    "too many tokens in the messages",
    "reduce the length of the messages",
)
_EXPLICIT_LIMIT_RE = re.compile(
    r"(?:at most|maximum(?: of| is)?|<=?|up to|limit(?: is| of|:)?)\s*"
    r"(\d{4,7})\b",
    re.IGNORECASE,
)


def _estimate_input_tokens(request: CandidateRequest) -> int:
    chars = sum(len(m.content or "") for m in request.messages)
    return chars // 3 + 2048


def _parse_400_output_adjustment(
    message: str, key: str, cap: int
) -> tuple[str, int] | None:
    lowered = message.lower()
    if "400" not in lowered:
        return None
    if any(hint in lowered for hint in _PROMPT_TOO_LONG_HINTS):
        return None
    if not any(hint in lowered for hint in _TOKEN_400_HINTS):
        return None
    if (
        key == "max_tokens"
        and "max_completion_tokens" in lowered
        and ("unsupported" in lowered or "not supported" in lowered)
    ):
        return "max_completion_tokens", cap
    match = _EXPLICIT_LIMIT_RE.search(message)
    if match is not None:
        limit = int(match.group(1))
        if 512 <= limit < cap:
            return key, limit
    if cap > 2048:
        return key, max(2048, cap // 2)
    return None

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
        route_store: ModelRouteStore | None = None,
        providers: Mapping[str, ProviderEntry] | None = None,
        env: Mapping[str, str] | None = None,
        factory: ProviderFactory = _default_provider_factory,
        catalog_store: ModelCatalogStore | None = None,
        remote_fetcher: RemoteModelFetcher = _default_remote_fetcher,
        extra_parameters: Mapping[str, Any] | None = None,
        _graph: _GraphState | None = None,
    ) -> None:
        self._graph = _graph or _GraphState(
            models=dict(models),
            backends=dict(backends),
            providers=dict(providers or {}),
            env=env or {},
            factory=factory,
            catalog_store=catalog_store,
            remote_fetcher=remote_fetcher,
            default_alias=model_alias,
            base_default=model_alias,
        )
        self._models = self._graph.models
        self._backends = self._graph.backends
        self._specialist = specialist
        self._model_alias = model_alias
        self._route_store = route_store
        self._usage_recorder = usage_recorder
        self._daily_warn_usd = daily_warn_usd
        self._budget_alert = budget_alert
        self._extra_parameters = dict(extra_parameters or {})
        self._param_overlays: dict[Any, ModelProvider] = {}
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
        route_store: ModelRouteStore | None = None,
        catalog_store: ModelCatalogStore | None = None,
        remote_fetcher: RemoteModelFetcher = _default_remote_fetcher,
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
            backends[alias] = _build_backend(
                p_entry, m_entry, api_key, factory
            )
        alias = configured_model_alias(config, specialist)
        main_alias = configured_model_alias(config, "main")
        return cls(
            models=config.models,
            backends=backends,
            specialist=specialist,
            model_alias=alias,
            usage_recorder=usage_recorder,
            daily_warn_usd=config.budget.daily_warn_usd,
            budget_alert=budget_alert,
            route_store=route_store,
            providers=config.providers,
            env=env,
            factory=factory,
            catalog_store=catalog_store,
            remote_fetcher=remote_fetcher,
            _graph=_GraphState(
                models=dict(config.models),
                backends=backends,
                providers=dict(config.providers),
                env=env,
                factory=factory,
                catalog_store=catalog_store,
                remote_fetcher=remote_fetcher,
                default_alias=main_alias,
                base_default=main_alias,
            ),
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
            route_store=self._route_store,
            extra_parameters=self._extra_parameters,
            _graph=self._graph,
        )
        cloned._alerted_day = self._alerted_day
        return cloned

    def with_parameters(
        self, extra_parameters: Mapping[str, Any]
    ) -> RoutingModelProvider:
        """Clone route with merged OpenAI default_parameters (e.g. reasoning tier)."""
        merged = {**self._extra_parameters, **extra_parameters}
        cloned = RoutingModelProvider(
            models=self._models,
            backends=self._backends,
            specialist=self._specialist,
            model_alias=self._model_alias,
            usage_recorder=self._usage_recorder,
            daily_warn_usd=self._daily_warn_usd,
            budget_alert=self._budget_alert,
            route_store=self._route_store,
            extra_parameters=merged,
            _graph=self._graph,
        )
        cloned._alerted_day = self._alerted_day
        return cloned

    async def close_overlays(self) -> None:
        """Close only ephemeral parameter-overlay clients owned by this view."""
        for overlay in self._param_overlays.values():
            if overlay not in self._backends.values():
                await _close_one_backend(overlay)
        self._param_overlays.clear()

    def current_alias(self) -> str:
        """Resolve the effective alias, honoring live /model overrides."""
        if self._route_store is not None:
            override = self._route_store.get(self._specialist)
            if override in self._backends:
                return override
        explicit = self._model_alias != self._graph.base_default
        if explicit:
            return self._model_alias
        if self._graph.default_alias in self._backends:
            return self._graph.default_alias
        return self._model_alias

    @property
    def model_id(self) -> str | None:
        """Expose the active model id so nextloop records it on attempts."""
        entry = self._models.get(self.current_alias())
        return entry.model_id if entry is not None else None

    def describe_models(self) -> dict[str, Any]:
        """Describe current and switchable models for IM and Web pickers."""
        cur = self.current_alias()
        entry = self._models.get(cur)
        overridden = (
            bool(self._route_store.get(self._specialist))
            if self._route_store is not None
            else False
        )
        return {
            "specialist": self._specialist,
            "model": cur,
            "model_id": entry.model_id if entry is not None else cur,
            "vision": bool(entry and entry.vision),
            "context_window": (
                entry.context_window if entry is not None
                else DEFAULT_CONTEXT_WINDOW
            ),
            "override": overridden,
            "available": [
                {
                    "alias": alias,
                    "model_id": m.model_id,
                    "vision": m.vision,
                    "fallback": m.fallback,
                    "context_window": m.context_window,
                }
                for alias, m in self._models.items()
                if alias in self._backends
            ],
        }

    def switch_model(self, alias: str) -> dict[str, Any]:
        """Persist a model override for this specialist; applies next turn."""
        if self._route_store is None:
            raise ValueError("model switching is not configured")
        cleaned = alias.strip()
        is_reset = cleaned in ("", "default", "reset")
        if not is_reset and cleaned not in self._backends:
            raise ValueError(f"unknown or unconfigured model alias '{alias}'")
        self._route_store.set(self._specialist, cleaned)
        return self.describe_models()

    def _provider_and_key(self, name: str) -> tuple[ProviderEntry, str]:
        cleaned = name.strip() or self._default_provider_name()
        p_entry = self._graph.providers.get(cleaned)
        if p_entry is None:
            raise ValueError(f"unknown provider '{cleaned}'")
        api_key = self._graph.env.get(p_entry.api_key_env, "").strip()
        if not api_key:
            raise ValueError(
                f"provider '{cleaned}' missing API key "
                f"({p_entry.api_key_env})"
            )
        return p_entry, api_key

    def _default_provider_name(self) -> str:
        cur = self._models.get(self.current_alias())
        if cur is not None and cur.provider in self._graph.providers:
            return cur.provider
        return next(iter(self._graph.providers), "")

    def catalog_info(self) -> dict[str, Any]:
        """Describe all configured models and secret-safe provider metadata."""
        return {
            "default": self._graph.default_alias,
            "models": [
                {
                    "alias": alias,
                    "model_id": m.model_id,
                    "provider": m.provider,
                    "vision": m.vision,
                    "fallback": m.fallback,
                    "context_window": m.context_window,
                    "usable": alias in self._backends,
                }
                for alias, m in self._graph.models.items()
            ],
            "providers": [
                {
                    "name": p.name,
                    "protocol": p.protocol,
                    "base_url": p.base_url,
                    "has_api_key": bool(
                        self._graph.env.get(p.api_key_env, "").strip()
                    ),
                }
                for p in self._graph.providers.values()
            ],
        }

    async def upsert_model(
        self,
        alias: str,
        *,
        model_id: str,
        provider: str = "",
        vision: bool = False,
        fallback: str = "",
        input_cost_per_1m: float = 0.0,
        output_cost_per_1m: float = 0.0,
        context_window: int = DEFAULT_CONTEXT_WINDOW,
    ) -> dict[str, Any]:
        """Add or update a model alias live across all specialists."""
        clean = validate_catalog_entry(
            CatalogEntry(
                alias=alias,
                provider=provider.strip() or self._default_provider_name(),
                model_id=model_id,
                fallback=fallback,
                vision=vision,
                input_cost_per_1m=input_cost_per_1m,
                output_cost_per_1m=output_cost_per_1m,
                context_window=context_window,
            )
        )
        p_entry, api_key = self._provider_and_key(clean.provider)
        entry = ModelEntry(
            alias=clean.alias,
            provider=clean.provider,
            model_id=clean.model_id,
            fallback=clean.fallback,
            vision=clean.vision,
            input_cost_per_1m=clean.input_cost_per_1m,
            output_cost_per_1m=clean.output_cost_per_1m,
            context_window=clean.context_window,
        )
        backend = _build_backend(
            p_entry, entry, api_key, self._graph.factory
        )
        old = self._backends.get(clean.alias)
        self._models[clean.alias] = entry
        self._backends[clean.alias] = backend
        if self._graph.catalog_store is not None:
            self._graph.catalog_store.upsert(clean)
        if old is not None:
            await _close_one_backend(old)
        return self.for_specialist(
            self._specialist, clean.alias
        ).describe_models()

    async def remove_model(self, alias: str) -> None:
        """Remove an alias live, clear routes pointing to it, and persist."""
        cleaned = alias.strip()
        if cleaned not in self._models:
            raise ValueError(f"unknown model alias '{alias}'")
        usable = [a for a in self._models if a in self._backends]
        if cleaned in self._backends and len(usable) <= 1:
            raise ValueError("cannot remove the last usable model")
        self._models.pop(cleaned, None)
        old = self._backends.pop(cleaned, None)
        if self._graph.default_alias == cleaned:
            self._graph.default_alias = next(iter(self._backends), "")
        if self._graph.catalog_store is not None:
            self._graph.catalog_store.remove(cleaned)
        if self._route_store is not None:
            for role, mapped in self._route_store.all().items():
                if mapped == cleaned:
                    self._route_store.set(role, None)
        if old is not None:
            await _close_one_backend(old)

    def set_default_model(self, alias: str) -> dict[str, Any]:
        """Set the shared default model for all default-following roles."""
        cleaned = alias.strip()
        if cleaned not in self._backends:
            raise ValueError(f"unknown or unconfigured model alias '{alias}'")
        self._graph.default_alias = cleaned
        if self._graph.catalog_store is not None:
            self._graph.catalog_store.set_default(cleaned)
        return self.catalog_info()

    async def fetch_remote_models(self, provider: str = "") -> list[str]:
        """Fetch live model IDs from the configured provider gateway."""
        p_entry, api_key = self._provider_and_key(provider)
        raw = await self._graph.remote_fetcher(p_entry, api_key)
        return sorted({m.strip() for m in raw if m.strip()})

    def has_usable_backend(self) -> bool:
        """Return whether this specialist has a callable model/backend chain."""
        return bool(self._fallback_chain())

    async def close(self) -> None:
        """Close each distinct backend and overlay client in this graph."""
        await self.close_overlays()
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
        alias = self.current_alias()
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
        thread_key, task_id, watch_id = USAGE_LINEAGE.get()
        ev = UsageEvent(
            specialist=self._specialist,
            provider_name=model.provider,
            model_id=model.model_id,
            input_tokens=usage.input_tokens or 0,
            output_tokens=usage.output_tokens or 0,
            cached_tokens=usage.cached_input_tokens or 0,
            est_cost_usd=estimate_cost_usd(model, usage),
            thread_key=thread_key,
            task_id=task_id,
            watch_id=watch_id,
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

    def _backend_base_url(self, backend: ModelProvider) -> str:
        if isinstance(backend, VisionModelProvider):
            return backend._base_url
        return str(getattr(backend, "base_url", ""))

    def _output_budget_params(
        self,
        model: ModelEntry,
        backend: ModelProvider,
        request: CandidateRequest,
    ) -> dict[str, Any]:
        cache_key = (self._backend_base_url(backend), model.model_id)
        learned = self._graph.learned_output_limits.get(cache_key)
        if learned is not None:
            key, cap = learned
        else:
            key = "max_tokens"
            cap = model.max_output_tokens or default_max_output_tokens(
                model.context_window
            )
        est_in = _estimate_input_tokens(request)
        remaining = max(2048, model.context_window - est_in - 512)
        return {key: min(cap, remaining)}

    def _target_with_params(
        self,
        backend: ModelProvider,
        params: Mapping[str, Any],
        *,
        drop: tuple[str, ...] = (),
    ) -> ModelProvider:
        merged = {**params, **self._extra_parameters}
        if not merged and not drop:
            return backend
        fingerprint = json.dumps(merged, sort_keys=True, default=str)
        cache_id = (id(backend), fingerprint, drop)
        cached = self._param_overlays.get(cache_id)
        if cached is None:
            cached = self._overlay_backend(backend, merged, drop)
            self._param_overlays[cache_id] = cached
        return cached

    @staticmethod
    def _overlay_backend(
        backend: ModelProvider,
        merged: Mapping[str, Any],
        drop: tuple[str, ...],
    ) -> ModelProvider:
        if not drop:
            return overlay_backend_params(backend, merged)
        if isinstance(backend, VisionModelProvider):
            base_params = {
                k: v
                for k, v in backend.default_parameters.items()
                if k not in drop
            }
            inner = RoutingModelProvider._overlay_backend(
                backend._inner, merged, drop
            )
            return VisionModelProvider(
                inner,
                vision=backend._vision,
                protocol=backend._protocol,
                base_url=backend._base_url,
                api_key=backend._api_key,
                model_id=backend._model_id,
                http=backend._http,
                default_parameters={**base_params, **merged},
            )
        raw_params = getattr(backend, "default_parameters", None)
        if not isinstance(raw_params, Mapping):
            return overlay_backend_params(backend, merged)
        base = {
            k: v for k, v in raw_params.items() if k not in drop
        }
        if isinstance(backend, AnthropicProvider):
            cloned_ant = AnthropicProvider(
                model_id=backend.model_id,
                base_url=backend.base_url,
                api_key=backend.api_key,
                default_parameters={**base, **merged},
                timeout_seconds=backend.timeout_seconds,
                http_client=backend.http_client,
            )
            return cloned_ant
        if isinstance(backend, OpenAIProvider):
            cloned_oai = OpenAIProvider(
                model_id=backend.model_id,
                base_url=backend.base_url,
                api_key=backend.api_key,
                default_parameters={**base, **merged},
                timeout_seconds=backend.timeout_seconds,
                http_client=backend.http_client,
            )
            return cloned_oai
        return overlay_backend_params(backend, merged)

    async def _call_target(
        self,
        target: ModelProvider,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        if emit is not None and hasattr(target, "complete_with_preview"):
            preview_fn = target.complete_with_preview
            res: ModelResponse = await preview_fn(
                request, attempt=attempt, cancel=cancel, emit=emit
            )
            return res
        return await target.complete(request, attempt=attempt, cancel=cancel)

    async def _invoke(
        self,
        model: ModelEntry,
        backend: ModelProvider,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        budget = self._output_budget_params(model, backend, request)
        drop: tuple[str, ...] = ()
        if (
            "max_completion_tokens" in budget
            and "max_tokens" not in self._extra_parameters
        ):
            drop = ("max_tokens",)
        target = self._target_with_params(backend, budget, drop=drop)
        try:
            return await self._call_target(
                target,
                request,
                attempt=attempt,
                cancel=cancel,
                emit=emit,
            )
        except ProviderError as exc:
            if exc.partial_output or len(budget) != 1:
                raise
            key, cap = next(iter(budget.items()))
            adjusted = _parse_400_output_adjustment(str(exc), key, cap)
            if adjusted is None:
                raise
            new_key, new_cap = adjusted
            drop = ("max_tokens",) if new_key != key else ()
            retry_target = self._target_with_params(
                backend, {new_key: new_cap}, drop=drop
            )
            res = await self._call_target(
                retry_target,
                request,
                attempt=attempt,
                cancel=cancel,
                emit=emit,
            )
            cache_key = (self._backend_base_url(backend), model.model_id)
            self._graph.learned_output_limits[cache_key] = (new_key, new_cap)
            return res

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
                f"No configured provider for model alias '{self.current_alias()}'"
            )
        last_err: ProviderError | None = None
        for idx, (_, model, backend) in enumerate(chain):
            try:
                resp = await self._invoke(
                    model,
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


_IMAGE_ATT_RE = re.compile(
    r"^-\s+image:\S+\s+\([^,]+,\s*([^,]+),\s*path=(.+?)\)(?:\s*\|.*)?$",
    re.MULTILINE,
)
_VISION_MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _read_image_data(mime: str, raw_path: str) -> tuple[str, str] | None:
    import base64
    from pathlib import Path

    path = Path(raw_path.strip())
    try:
        if not path.is_file() or path.stat().st_size > _VISION_MAX_IMAGE_BYTES:
            return None
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        return None
    media = mime.strip() or "image/png"
    return media, encoded


def _openai_tools(request: CandidateRequest) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": dict(t.parameters),
            },
        }
        for t in request.tools
    ]


def _openai_vision_messages(
    request: CandidateRequest, target_idx: int, images: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    from nextloop.adapters.openai import OpenAIProvider

    out = [OpenAIProvider._message(m) for m in request.messages]
    msg = request.messages[target_idx]
    parts: list[dict[str, Any]] = [{"type": "text", "text": msg.content}]
    for media, b64 in images:
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{media};base64,{b64}"},
            }
        )
    out[target_idx]["content"] = parts
    return out


def _anthropic_vision_messages(
    request: CandidateRequest, target_idx: int, images: list[tuple[str, str]]
) -> tuple[str, list[dict[str, Any]]]:
    from nextloop.adapters.anthropic import AnthropicProvider

    system = "\n\n".join(
        m.content for m in request.messages if m.role == "system"
    )
    msgs = [dict(m) for m in AnthropicProvider._messages(request.messages)]
    non_system_before = sum(
        1 for m in request.messages[:target_idx] if m.role != "system"
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": media, "data": b64},
        }
        for media, b64 in images
    ]
    user_text = request.messages[target_idx].content
    blocks.append({"type": "text", "text": user_text})
    msgs[non_system_before]["content"] = blocks
    return system, msgs


def _vision_usage(raw: Any) -> ModelUsage | None:
    if not isinstance(raw, Mapping):
        return None
    details = raw.get("prompt_tokens_details") or {}
    cached = (
        details.get("cached_tokens") if isinstance(details, Mapping) else None
    )
    return ModelUsage(
        input_tokens=raw.get("prompt_tokens") or raw.get("input_tokens"),
        output_tokens=raw.get("completion_tokens") or raw.get("output_tokens"),
        cached_input_tokens=cached,
    )


def _anthropic_finish_reason(stop: str, calls: Sequence[Any]) -> Any:
    from nextloop import FinishReason

    if stop == "tool_use" or calls:
        return FinishReason.TOOL_CALLS
    if stop == "max_tokens":
        return FinishReason.LENGTH
    return FinishReason.STOP


def _parse_openai_vision(data: Mapping[str, Any]) -> ModelResponse:
    from nextloop import FinishReason, ToolCall

    choices = data.get("choices") or []
    first = choices[0] if choices else {}
    msg = first.get("message") or {}
    raw_calls = msg.get("tool_calls") or []
    calls = tuple(
        ToolCall(
            call_id=str(c.get("id", "")),
            name=str((c.get("function") or {}).get("name", "")),
            arguments=str((c.get("function") or {}).get("arguments", "")),
        )
        for c in raw_calls
        if isinstance(c, Mapping)
    )
    reason_map = {
        "tool_calls": FinishReason.TOOL_CALLS,
        "length": FinishReason.LENGTH,
        "content_filter": FinishReason.CONTENT_FILTER,
    }
    reason = reason_map.get(
        str(first.get("finish_reason", "")),
        FinishReason.TOOL_CALLS if calls else FinishReason.STOP,
    )
    return ModelResponse(
        content=str(msg.get("content") or ""),
        tool_calls=calls,
        finish_reason=reason,
        usage=_vision_usage(data.get("usage")),
    )


def _parse_anthropic_vision(data: Mapping[str, Any]) -> ModelResponse:
    import json as _json

    from nextloop import ToolCall

    texts: list[str] = []
    calls: list[ToolCall] = []
    for b in data.get("content") or []:
        if not isinstance(b, Mapping):
            continue
        if b.get("type") == "text":
            texts.append(str(b.get("text", "")))
        elif b.get("type") == "tool_use":
            calls.append(
                ToolCall(
                    call_id=str(b.get("id", "")),
                    name=str(b.get("name", "")),
                    arguments=_json.dumps(b.get("input") or {}),
                )
            )
    stop = str(data.get("stop_reason", ""))
    reason = _anthropic_finish_reason(stop, calls)
    return ModelResponse(
        content="".join(texts),
        tool_calls=tuple(calls),
        finish_reason=reason,
        usage=_vision_usage(data.get("usage")),
    )


def _parse_vision_response(
    protocol: str, data: Mapping[str, Any]
) -> ModelResponse:
    if protocol == "anthropic":
        return _parse_anthropic_vision(data)
    return _parse_openai_vision(data)


class VisionModelProvider:
    """Expands local [Attachments] image markers into native multimodal blocks."""

    def __init__(
        self,
        inner: ModelProvider,
        *,
        vision: bool,
        protocol: str = "openai",
        base_url: str = "",
        api_key: str = "",
        model_id: str = "",
        http: Any | None = None,
        default_parameters: Mapping[str, Any] | None = None,
    ) -> None:
        self._inner = inner
        self._vision = vision
        self._protocol = protocol.strip().lower()
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model_id = model_id
        self._http = http
        params = dict(default_parameters or {})
        if "max_completion_tokens" not in params:
            params = {"max_tokens": DEFAULT_MAX_OUTPUT_TOKENS, **params}
        self.default_parameters: dict[str, Any] = params

    @staticmethod
    def _extract_images(
        request: CandidateRequest,
    ) -> tuple[int, list[tuple[str, str]]]:
        for idx in range(len(request.messages) - 1, -1, -1):
            msg = request.messages[idx]
            if msg.role != "user" or not msg.content:
                continue
            images: list[tuple[str, str]] = []
            for match in _IMAGE_ATT_RE.finditer(msg.content):
                loaded = _read_image_data(match.group(1), match.group(2))
                if loaded is not None:
                    images.append(loaded)
            if images:
                return idx, images[:4]
            return -1, []
        return -1, []

    def _payload(
        self, request: CandidateRequest, idx: int, images: list[tuple[str, str]]
    ) -> tuple[str, dict[str, Any], dict[str, str]]:
        headers = {"Content-Type": "application/json"}
        if self._protocol == "anthropic":
            system, msgs = _anthropic_vision_messages(request, idx, images)
            headers["x-api-key"] = self._api_key
            headers["anthropic-version"] = "2023-06-01"
            params = {
                k: v for k, v in self.default_parameters.items()
                if k != "stream_options"
            }
            body: dict[str, Any] = {
                **params,
                "model": self._model_id,
                "messages": msgs,
                "stream": False,
            }
            if system:
                body["system"] = system
            if request.tools:
                body["tools"] = [
                    {
                        "name": t.name,
                        "description": t.description,
                        "input_schema": dict(t.parameters),
                    }
                    for t in request.tools
                ]
            return f"{self._base_url}/v1/messages", body, headers
        headers["Authorization"] = f"Bearer {self._api_key}"
        params = {
            k: v for k, v in self.default_parameters.items()
            if k != "stream_options"
        }
        body = {
            **params,
            "model": self._model_id,
            "messages": _openai_vision_messages(request, idx, images),
            "stream": False,
        }
        if request.tools:
            body["tools"] = _openai_tools(request)
        return f"{self._base_url}/chat/completions", body, headers

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        return await self._run(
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
        return await self._run(
            request, attempt=attempt, cancel=cancel, emit=emit
        )

    async def _post_vision(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> Any:
        import httpx

        if self._http is not None:
            return await self._http.post(url, json=body, headers=headers)
        async with httpx.AsyncClient(timeout=120.0) as client:
            return await client.post(url, json=body, headers=headers)

    async def _run(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        idx, images = (
            self._extract_images(request) if self._vision else (-1, [])
        )
        if idx < 0 or not self._base_url or not self._model_id:
            return await self._delegate(
                request, attempt=attempt, cancel=cancel, emit=emit
            )
        url, body, headers = self._payload(request, idx, images)
        resp = await self._post_vision(url, body, headers)
        if resp.status_code >= 400:
            code = resp.status_code
            raise ProviderError(
                f"Vision request failed: HTTP {code}",
                retryable=code in (408, 409, 429) or code >= 500,
            )
        parsed = _parse_vision_response(self._protocol, resp.json())
        if emit is not None and parsed.content:
            emit({"channel": "content", "delta": parsed.content})
        return parsed

    async def _delegate(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        preview_fn = getattr(self._inner, "complete_with_preview", None)
        if emit is not None and callable(preview_fn):
            res: ModelResponse = await preview_fn(
                request, attempt=attempt, cancel=cancel, emit=emit
            )
            return res
        return await self._inner.complete(
            request, attempt=attempt, cancel=cancel
        )

    async def close(self) -> None:
        await _close_one_backend(self._inner)
