"""Multi-provider routing, automatic fallback chain, and token/cost accounting.

Spec / Ownership:
- Wraps nextloop ModelProvider (including complete_with_preview token deltas)
  without modifying nextloop core.
- Resolves model alias per specialist, retries retryable ProviderErrors across
  a cycle-safe fallback chain, and emits usage records + daily budget alerts.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import ssl
import tempfile
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    AnthropicProvider,
    CandidateRequest,
    FinishReason,
    Message,
    ModelProvider,
    ModelResponse,
    ModelUsage,
    OpenAIProvider,
    OpenAIResponsesProvider,
    ProviderError,
)

from nika.config import (
    DEFAULT_EVAL_MAX_TOKENS,
    DEFAULT_EVAL_MODEL,
    DEFAULT_EVAL_TIMEOUT,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL_ALIAS,
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    default_max_output_tokens,
    upsert_secret_env,
)
from nika.config import (
    canonical_protocol as _canonical_protocol,
)
from nika.contracts import UsageEvent as UsageEvent
from nika.core.context_meter import CONTEXT_METERS
from nika.error_view import redact_error_text
from nika.model_catalog import (
    DEFAULT_CONTEXT_WINDOW,
    CatalogEntry,
    CatalogProviderEntry,
    ModelCatalogStore,
    validate_catalog_entry,
    validate_catalog_provider,
)
from nika.model_routes import ModelRouteStore
from nika.models.chatgpt_auth import (
    OPENAI_API_BASE_URL,
    ChatGPTAuthError,
    ChatGPTAuthStore,
    ChatGPTLoginManager,
    ChatGPTResponsesProvider,
    fetch_chatgpt_models,
    stream_responses_body,
    strip_chatgpt_forbidden_params,
    translate_chatgpt_error,
)

logger = logging.getLogger(__name__)

USAGE_LINEAGE: ContextVar[tuple[str, str, str]] = ContextVar(
    "nika_usage_lineage", default=("", "", "")
)
USAGE_CONTEXT: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "nika_usage_context", default=None
)


UsageRecorder = Callable[[UsageEvent], Awaitable[float]]
BudgetAlertCallback = Callable[[float, float], Awaitable[None]]
ProviderFactory = Callable[[ProviderEntry, ModelEntry, str], ModelProvider]
RemoteModelFetcher = Callable[[ProviderEntry, str], Awaitable[list[str]]]


_RESERVED_TRANSPORT_KEYS = frozenset(
    {"model", "messages", "stream", "tools", "system", "input"}
)
_RESPONSES_LEGACY_TOKEN_KEYS = ("max_completion_tokens", "max_tokens")


def _strip_reserved_transport_keys(
    raw: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        k: v for k, v in raw.items() if k not in _RESERVED_TRANSPORT_KEYS
    }


def _normalize_responses_params(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Map chat-style budget/effort keys onto Responses wire parameters."""
    params = _strip_reserved_transport_keys(raw)
    params.pop("stream_options", None)
    if params.get("max_output_tokens") is None:
        params.pop("max_output_tokens", None)
        for legacy in _RESPONSES_LEGACY_TOKEN_KEYS:
            if params.get(legacy) is not None:
                params["max_output_tokens"] = params[legacy]
                break
    for legacy in _RESPONSES_LEGACY_TOKEN_KEYS:
        params.pop(legacy, None)
    if "reasoning_effort" in params:
        effort = params.pop("reasoning_effort")
        if effort is not None:
            existing = params.get("reasoning")
            reasoning = dict(existing) if isinstance(existing, Mapping) else {}
            if reasoning.get("effort") is None:
                reasoning["effort"] = effort
            params["reasoning"] = reasoning
    return params


_REASONING_PARAM_KEYS = ("thinking", "reasoning_effort", "reasoning")
_REASONING_400_HINTS = (
    "thinking",
    "reasoning_effort",
    "reasoning",
    "unrecognized",
    "unsupported_parameter",
    "extra inputs",
    "unknown field",
    "unknown parameter",
)


def _normalize_request_parameters(
    protocol: str, raw: Mapping[str, Any]
) -> dict[str, Any]:
    """Adapt per-request overrides (e.g. compaction_parameters) to protocol."""
    if not raw:
        return {}
    params = _strip_reserved_transport_keys(raw)
    if protocol == "anthropic":
        params.pop("reasoning_effort", None)
        params.pop("reasoning", None)
        return params
    if protocol == "openai-responses":
        thinking = params.pop("thinking", None)
        normalized = _normalize_responses_params(params)
        if (
            isinstance(thinking, Mapping)
            and thinking.get("type") == "disabled"
            and "reasoning" not in normalized
        ):
            normalized["reasoning"] = {"effort": "low"}
        return normalized
    return params


_INTERRUPTED_TOOL_RESULT = (
    "[interrupted: tool result was not recorded before process restart]"
)


def _interrupted_tool_results(pending: Mapping[str, str]) -> list[Message]:
    return [
        Message(
            role="tool",
            content=_INTERRUPTED_TOOL_RESULT,
            name=name,
            tool_call_id=call_id,
        )
        for call_id, name in pending.items()
    ]


def _ensure_tool_response_pairing(
    messages: tuple[Message, ...],
) -> tuple[Message, ...]:
    """Pair dangling assistant tool_calls with explicit interrupted outputs.

    OpenAI Chat Completions and Responses both reject the whole request with
    HTTP 400 when any assistant tool_call lacks a matching tool response (e.g.
    a turn interrupted mid-tool-batch). Healthy transcripts are returned as the
    exact same tuple so canonical bytes and KV-cache prefixes are untouched.
    """
    out: list[Message] = []
    pending: dict[str, str] = {}
    for msg in messages:
        if msg.role == "tool":
            if msg.tool_call_id:
                pending.pop(msg.tool_call_id, None)
        else:
            out.extend(_interrupted_tool_results(pending))
            pending.clear()
            if msg.role == "assistant":
                pending.update(
                    (call.call_id, call.name)
                    for call in msg.tool_calls
                    if call.call_id
                )
        out.append(msg)
    out.extend(_interrupted_tool_results(pending))
    return tuple(out) if len(out) != len(messages) else messages


def _with_paired_tool_responses(
    request: CandidateRequest, *, purpose: str = "request"
) -> CandidateRequest:
    paired = _ensure_tool_response_pairing(request.messages)
    if paired is request.messages:
        return request
    logger.warning(
        "Synthesized %d missing tool response(s) for %s in session %s turn %s",
        len(paired) - len(request.messages),
        purpose,
        request.session_id,
        request.turn,
    )
    return replace(request, messages=paired)


def _adapt_request_for_protocol(
    target: ModelProvider, request: CandidateRequest
) -> CandidateRequest:
    adapted = _with_paired_tool_responses(request)
    params = _normalize_request_parameters(
        _backend_protocol(target), adapted.parameters
    )
    if params == adapted.parameters:
        return adapted
    return replace(adapted, parameters=params)


def _is_reasoning_param_400(exc: ProviderError) -> bool:
    lowered = str(exc).lower()
    if "400" not in lowered and "bad_request" not in lowered:
        return False
    return any(hint in lowered for hint in _REASONING_400_HINTS)


_CHAT_ROUTE_PATTERN = r"route[\s:'\"]*chat_completions\b"
_CHAT_ROUTE_UNSUPPORTED_RE = re.compile(
    rf"(?:not\s+support(?:\s+the)?\s+{_CHAT_ROUTE_PATTERN}"
    rf"|unsupported\s+{_CHAT_ROUTE_PATTERN}"
    rf"|{_CHAT_ROUTE_PATTERN}['\"]?\s*(?::\s*|\s+is\s+|\s+)"
    rf"(?:not\s+supported|unsupported)\b"
    rf"|chat_completions['\"]?\s+route\s+(?:is\s+)?"
    rf"(?:not\s+supported|unsupported)\b)",
    re.IGNORECASE,
)
_HTTP_STATUS_RE = re.compile(r"\bhttp\s+(\d{3})\b", re.IGNORECASE)


def _is_chat_completions_route_unsupported(exc: ProviderError) -> bool:
    return _CHAT_ROUTE_UNSUPPORTED_RE.search(str(exc)) is not None


def _http_status_code(exc: ProviderError) -> str:
    code = (exc.code or "").strip()
    if code:
        return code
    match = _HTTP_STATUS_RE.search(str(exc))
    return match.group(1) if match else ""


def _is_responses_endpoint_unusable(exc: ProviderError) -> bool:
    """Gateway lacks /responses or requires a native Codex harness."""
    if exc.partial_output:
        return False
    status = _http_status_code(exc)
    if status in ("404", "501"):
        return True
    lowered = str(exc).lower()
    return status == "403" and (
        "codex_harness_needed" in lowered
        or "native codex clients only" in lowered
    )


def _is_chatgpt_provider(entry: ProviderEntry) -> bool:
    return entry.auth.strip().lower() == "chatgpt"


def _is_chatgpt_backend(backend: ModelProvider) -> bool:
    inner = backend._inner if isinstance(backend, VisionModelProvider) else backend
    return isinstance(inner, ChatGPTResponsesProvider)


def _default_provider_factory(
    entry: ProviderEntry,
    model: ModelEntry,
    api_key: str,
    *,
    auth_store: ChatGPTAuthStore | None = None,
) -> ModelProvider:
    proto = _canonical_protocol(entry.protocol)
    if proto not in ("openai", "anthropic", "openai-responses"):
        raise ValueError(f"unsupported provider protocol: {entry.protocol!r}")
    cap = model.max_output_tokens or default_max_output_tokens(
        model.context_window
    )
    if "input" in entry.parameters:
        logger.warning(
            "provider %r parameter 'input' is reserved and will be stripped",
            entry.name,
        )
    if _is_chatgpt_provider(entry):
        params = strip_chatgpt_forbidden_params(
            {
                "store": False,
                **_normalize_responses_params(entry.parameters),
            }
        )
        params["store"] = False
        return ChatGPTResponsesProvider(
            auth_store=auth_store or ChatGPTAuthStore(),
            model_id=model.model_id,
            base_url=entry.base_url or OPENAI_API_BASE_URL,
            api_key=api_key,
            default_parameters=params,
            timeout_seconds=entry.timeout_seconds,
        )
    if proto == "openai-responses":
        params = {
            "max_output_tokens": cap,
            **_normalize_responses_params(entry.parameters),
        }
        return OpenAIResponsesProvider(
            model_id=model.model_id,
            base_url=entry.base_url,
            api_key=api_key,
            default_parameters=params,
            timeout_seconds=entry.timeout_seconds,
        )
    if proto != "anthropic" and "max_completion_tokens" in entry.parameters:
        params = _strip_reserved_transport_keys(entry.parameters)
    else:
        params = {
            "max_tokens": cap,
            **_strip_reserved_transport_keys(entry.parameters),
        }
    if proto == "anthropic":
        params.pop("max_completion_tokens", None)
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
    url = entry.base_url.rstrip("/").removesuffix("/responses") + "/models"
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
    *,
    auth_store: ChatGPTAuthStore | None = None,
) -> ModelProvider:
    if factory is _default_provider_factory:
        backend = _default_provider_factory(
            entry, model, api_key, auth_store=auth_store
        )
    else:
        backend = factory(entry, model, api_key)
    if not model.vision:
        return backend
    raw_params = getattr(backend, "default_parameters", None)
    params = dict(raw_params) if isinstance(raw_params, Mapping) else None
    proto = (
        "openai-responses"
        if _is_chatgpt_provider(entry)
        else entry.protocol
    )
    return VisionModelProvider(
        backend,
        vision=True,
        protocol=proto,
        base_url=entry.base_url or OPENAI_API_BASE_URL,
        api_key=api_key,
        model_id=model.model_id,
        default_parameters=params,
    )


def _graph_auth_store(graph: _GraphState) -> ChatGPTAuthStore:
    if graph.auth_store is None:
        home = graph.home_dir
        if home is None and graph.catalog_store is not None:
            home = graph.catalog_store.path.parent
        graph.auth_store = ChatGPTAuthStore(home)
    return graph.auth_store


def _provider_key_or_token(entry: ProviderEntry, graph: _GraphState) -> str:
    if _is_chatgpt_provider(entry):
        creds = _graph_auth_store(graph).load()
        if creds is not None and creds.access_token:
            return creds.access_token
        return ""
    return graph.env.get(entry.api_key_env, "").strip()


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
    configured_aliases: dict[str, str] = field(default_factory=dict)
    catalog_pricing: dict[str, dict[str, float | None]] = field(
        default_factory=dict
    )
    learned_output_limits: dict[tuple[str, str, str], tuple[str, int]] = (
        field(default_factory=dict)
    )
    learned_output_limit_expiry: dict[tuple[str, str, str], float] = field(
        default_factory=dict
    )
    responses_routes: set[tuple[str, str]] = field(default_factory=set)
    upgraded_backends: dict[str, ModelProvider] = field(
        default_factory=dict
    )
    home_dir: Path | None = None
    auth_store: ChatGPTAuthStore | None = None
    login_manager: ChatGPTLoginManager | None = None


def _pricing_fields(m: ModelEntry | None) -> dict[str, Any]:
    inp = float(m.input_cost_per_1m) if m is not None else 0.0
    out = float(m.output_cost_per_1m) if m is not None else 0.0
    cached = m.cached_input_cost_per_1m if m is not None else None
    return {
        "input_cost_per_1m": inp,
        "output_cost_per_1m": out,
        "cached_input_cost_per_1m": cached,
        "priced": bool(inp > 0.0 or out > 0.0),
    }


_CATALOG_MODEL_HEADER_RE = re.compile(r'^\[models\."([^"]+)"\]\s*$')


def _sync_catalog_pricing(
    store: ModelCatalogStore,
    pricing: Mapping[str, Mapping[str, float | None]],
) -> None:
    """Persist explicit pricing (including 0.0 and cache rate) atomically."""
    if not pricing:
        return
    path = store._path
    if path.is_symlink() or not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    out: list[str] = []
    cur_alias: str | None = None
    seen_keys: set[str] = set()
    price_keys = (
        "input_cost_per_1m",
        "output_cost_per_1m",
        "cached_input_cost_per_1m",
    )

    def _flush(alias: str | None, seen: set[str]) -> None:
        if not alias or alias not in pricing:
            return
        for key in price_keys:
            if key in seen:
                continue
            val = pricing[alias].get(key)
            if val is not None:
                out.append(f"{key} = {float(val)}")

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            _flush(cur_alias, seen_keys)
            cur_alias = None
            seen_keys = set()
            match = _CATALOG_MODEL_HEADER_RE.match(stripped)
            if match:
                cur_alias = match.group(1)
            out.append(line)
            continue
        if cur_alias is not None and cur_alias in pricing:
            key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
            if key in price_keys:
                if key in pricing[cur_alias]:
                    val = pricing[cur_alias][key]
                    if val is not None:
                        out.append(f"{key} = {float(val)}")
                        seen_keys.add(key)
                    continue
                out.append(line)
                seen_keys.add(key)
                continue
        out.append(line)
    _flush(cur_alias, seen_keys)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".model-pricing-", suffix=".tmp", dir=path.parent
    )
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write("\n".join(out) + "\n")
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _classify_provider_error(exc: ProviderError) -> str:
    code = str(getattr(exc, "code", "") or "").strip()
    msg = str(exc).lower()
    if code == "429" or "429" in msg or "rate limit" in msg:
        return "rate_limit"
    if isinstance(exc, TimeoutError) or "timeout" in msg or "timed out" in msg:
        return "timeout"
    if code.startswith("5") or "http 5" in msg:
        return "server_error"
    if code == "400" and "max_tokens" in msg:
        return "output_limit"
    if code:
        return f"http_{code}"
    return "provider_error"



@dataclass(frozen=True)
class _ProtocolUsage(ModelUsage):
    """ModelUsage carrying cache-inclusion semantics across event payloads."""

    input_includes_cached: bool = True


def _tag_usage_protocol(res: ModelResponse, protocol: str) -> ModelResponse:
    if res.usage is None or protocol != "anthropic":
        return res
    u = res.usage
    tagged = _ProtocolUsage(
        input_tokens=u.input_tokens,
        output_tokens=u.output_tokens,
        cached_input_tokens=u.cached_input_tokens,
        input_includes_cached=False,
    )
    return replace(res, usage=tagged)


def estimate_cost_usd(
    model: ModelEntry,
    usage: ModelUsage | None,
    *,
    protocol: str = "openai",
) -> float:
    """Estimate completion USD cost with protocol-aware cache accounting."""
    if usage is None:
        return 0.0
    raw_in = max(0, int(usage.input_tokens or 0))
    out = max(0, int(usage.output_tokens or 0))
    cached = max(0, int(usage.cached_input_tokens or 0))
    uncached = (
        raw_in if protocol == "anthropic" else max(0, raw_in - cached)
    )
    if model.cached_input_cost_per_1m is None:
        mult = 0.1 if protocol == "anthropic" else 1.0
        cache_rate = model.input_cost_per_1m * mult
    else:
        cache_rate = model.cached_input_cost_per_1m
    return (
        (uncached / 1_000_000.0) * model.input_cost_per_1m
        + (cached / 1_000_000.0) * cache_rate
        + (out / 1_000_000.0) * model.output_cost_per_1m
    )


def _explicit_role_alias(config: NikaConfig, specialist: str) -> str:
    """Return a role's hard binding from config.toml, or '' if unbound.

    Explicitness comes from TOML field presence (``has_explicit_model``),
    never from comparing alias values against DEFAULT_MODEL_ALIAS or the
    catalog default.
    """
    route = config.specialists.get(specialist)
    explicit = bool(
        route is not None
        and route.has_explicit_model
        and route.model.strip() in config.models
    )
    if (
        specialist == "dreaming"
        and "dreaming" in config.models
        and not explicit
    ):
        return "dreaming"
    if not explicit or route is None:
        return ""
    return route.model.strip()


def configured_model_alias(config: NikaConfig, specialist: str) -> str:
    """Resolve a role's configured model alias from config plus catalog."""
    explicit = _explicit_role_alias(config, specialist)
    if explicit:
        return explicit
    if config.catalog_default and config.catalog_default in config.models:
        return config.catalog_default
    main_explicit = _explicit_role_alias(config, "main")
    if main_explicit:
        return main_explicit
    if DEFAULT_MODEL_ALIAS in config.models:
        return DEFAULT_MODEL_ALIAS
    return next(iter(config.models), DEFAULT_MODEL_ALIAS)


def _catalog_default_alias(catalog_store: ModelCatalogStore | None) -> str:
    if catalog_store is None:
        return ""
    try:
        return catalog_store.load().default
    except (OSError, ValueError):
        return ""


class _SharedClientOwner:
    """Borrow the base backend's HTTP pool; only the base backend closes it."""

    def __init__(self, owner: Any) -> None:
        self._owner = owner

    async def client(self) -> httpx.AsyncClient:
        client: httpx.AsyncClient = await self._owner.client()
        return client

    async def close(self) -> None:
        return None


def _share_overlay_client(base: Any, clone: Any) -> None:
    if base.http_client is None and hasattr(base, "_clients"):
        clone._clients = _SharedClientOwner(base._clients)


def _responses_base_url(url: str) -> str:
    return url.rstrip("/").removesuffix("/chat/completions")


def _responses_default_params(
    raw: Mapping[str, Any], model: ModelEntry
) -> dict[str, Any]:
    params = _normalize_responses_params(raw)
    if any(k in params for k in _TOKEN_PARAM_KEYS):
        return params
    cap = model.max_output_tokens or default_max_output_tokens(
        model.context_window
    )
    return {"max_output_tokens": cap, **params}


def _build_responses_backend(
    backend: ModelProvider, model: ModelEntry
) -> ModelProvider | None:
    """Upgrade an OpenAI chat backend (or vision wrapper) to Responses."""
    vision = backend if isinstance(backend, VisionModelProvider) else None
    inner = vision._inner if vision is not None else backend
    if not isinstance(inner, OpenAIProvider):
        return None
    upgraded_inner = OpenAIResponsesProvider(
        model_id=inner.model_id,
        base_url=_responses_base_url(inner.base_url),
        api_key=inner.api_key,
        default_parameters=_responses_default_params(
            inner.default_parameters, model
        ),
        timeout_seconds=inner.timeout_seconds,
        http_client=inner.http_client,
    )
    _share_overlay_client(inner, upgraded_inner)
    if vision is None:
        return upgraded_inner
    return VisionModelProvider(
        upgraded_inner,
        vision=vision._vision,
        protocol="openai-responses",
        base_url=_responses_base_url(vision._base_url),
        api_key=vision._api_key,
        model_id=vision._model_id,
        http=vision._http,
        default_parameters=_responses_default_params(
            vision.default_parameters, model
        ),
    )


def _sync_injected_client(backend: ModelProvider) -> None:
    """Honor http_client assigned onto a backend after construction."""
    target = (
        backend._inner
        if isinstance(backend, VisionModelProvider)
        else backend
    )
    client = getattr(target, "http_client", None)
    owner = getattr(target, "_clients", None)
    if client is None or owner is None:
        return
    if (
        getattr(owner, "_external", None) is None
        and getattr(owner, "_owned", None) is None
    ):
        owner._external = client


def _params_already_applied(
    backend: ModelProvider, merged: Mapping[str, Any]
) -> bool:
    params = getattr(backend, "default_parameters", None)
    if not isinstance(params, Mapping):
        return False
    if any(params.get(k) != v for k, v in merged.items()):
        return False
    if isinstance(backend, VisionModelProvider):
        inner_params = getattr(backend._inner, "default_parameters", None)
        if not isinstance(inner_params, Mapping):
            return False
        return all(inner_params.get(k) == v for k, v in merged.items())
    return True


def _backend_protocol(backend: ModelProvider) -> str:
    if isinstance(backend, AnthropicProvider):
        return "anthropic"
    if isinstance(backend, OpenAIResponsesProvider):
        return "openai-responses"
    if isinstance(backend, VisionModelProvider):
        return backend._protocol or "openai"
    return "openai"


def _merge_provider_params(
    protocol: str,
    base: Mapping[str, Any],
    extra: Mapping[str, Any],
) -> dict[str, Any]:
    if protocol != "openai-responses":
        return {**base, **extra}
    norm_extra = _normalize_responses_params(extra)
    merged = _normalize_responses_params({**base, **norm_extra})
    base_reasoning = base.get("reasoning")
    extra_reasoning = norm_extra.get("reasoning")
    if isinstance(base_reasoning, Mapping) and isinstance(
        extra_reasoning, Mapping
    ):
        merged["reasoning"] = {**base_reasoning, **extra_reasoning}
    return merged


def _clone_provider_with_params(
    backend: ModelProvider,
    extra: Mapping[str, Any],
    *,
    drop: tuple[str, ...] = (),
) -> ModelProvider:
    """Clone a supported backend (or vision wrapper) with merged params."""
    extra = _strip_reserved_transport_keys(extra)
    if not extra and not drop:
        return backend
    protocol = _backend_protocol(backend)
    if isinstance(backend, VisionModelProvider):
        base_vis = {
            k: v for k, v in backend.default_parameters.items() if k not in drop
        }
        inner = _clone_provider_with_params(backend._inner, extra, drop=drop)
        merged_vis = _merge_provider_params(protocol, base_vis, extra)
        if inner is backend._inner and merged_vis == backend.default_parameters:
            return backend
        return VisionModelProvider(
            inner,
            vision=backend._vision,
            protocol=backend._protocol,
            base_url=backend._base_url,
            api_key=backend._api_key,
            model_id=backend._model_id,
            http=backend._http,
            default_parameters=merged_vis,
        )
    if not isinstance(
        backend, (AnthropicProvider, OpenAIProvider, OpenAIResponsesProvider)
    ):
        return backend
    base = {
        k: v for k, v in backend.default_parameters.items() if k not in drop
    }
    merged = _merge_provider_params(protocol, base, extra)
    if merged == backend.default_parameters:
        return backend
    if isinstance(backend, ChatGPTResponsesProvider):
        cloned: ModelProvider = ChatGPTResponsesProvider(
            auth_store=backend.auth_store,
            model_id=backend.model_id,
            base_url=backend.base_url,
            api_key=backend.api_key,
            default_parameters=merged,
            timeout_seconds=backend.timeout_seconds,
            http_client=backend.http_client,
        )
    else:
        cloned = type(backend)(
            model_id=backend.model_id,
            base_url=backend.base_url,
            api_key=backend.api_key,
            default_parameters=merged,
            timeout_seconds=backend.timeout_seconds,
            http_client=backend.http_client,
        )
    _share_overlay_client(backend, cloned)
    return cloned


def overlay_backend_params(
    backend: ModelProvider,
    extra: Mapping[str, Any],
) -> ModelProvider:
    """Clone an OpenAI/Anthropic/Responses backend (or vision wrapper)."""
    return _clone_provider_with_params(backend, extra)


_OVERLAY_CACHE_MAX = 32
_GUESSED_LIMIT_TTL_SECONDS = 30 * 60
_REMAINING_TOKEN_BUCKET = 2048
_MIN_OUTPUT_CAP = 2048
_TOKEN_PARAM_KEYS = ("max_output_tokens", "max_completion_tokens", "max_tokens")
_BAD_REQUEST_HINTS = (
    "400",
    "invalid_request_error",
    "unsupported_parameter",
    "invalid_parameter",
    "bad_request",
    "context_length_exceeded",
)
_TOKEN_400_HINTS = (
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "completion tokens",
    "completion token",
    "output tokens",
    "output token",
)
_CONTEXT_OR_INPUT_HINTS = (
    "context length",
    "context window",
    "context limit",
    "context_length",
    "maximum context",
    "prompt is too long",
    "input is too long",
    "messages resulted in",
    "too many tokens in the messages",
    "reduce the length of the messages",
    "input tokens",
    "prompt tokens",
)
_TEMPORARY_CAP_HINTS = (
    "temporary",
    "capacity",
    "quota",
    "rate limit",
    "overloaded",
    "out of memory",
    "oom",
    "busy",
    "try again",
)
_TEMPORARY_WORD_RE = re.compile(r"\b(?:oom|busy)\b")
_PROMPT_NUM_RE = re.compile(r"\bprompt\s+\d+")
_PLUS_TOKENS_RE = re.compile(r"\b\d+\s*\+\s*\d+\b")
_GT_LIMIT_RE = re.compile(r">\s*(\d{2,7})\b")
_RANGE_LIMIT_RE = re.compile(r"\[\s*\d+\s*,\s*(\d{2,7})\s*\]")
_EXPLICIT_LIMIT_RE = re.compile(
    r"(?:at most|up to|above|<=|maximum(?: of| is)?|limit(?: is| of|:)?|"
    r"exceeds?(?:[^\d]{0,32}?of)?)\s*(\d{2,7})\b",
    re.IGNORECASE,
)
_MAX_ALLOWED_RE = re.compile(r"maximum[^\d]{0,40}?(\d{3,7})\b", re.IGNORECASE)
_TOKEN_SCOPED_LIMIT_RE = re.compile(
    r"(?:max_tokens|max_output_tokens|max_completion_tokens)"
    r"[^\n\d]{0,40}?(?:at most|up to|<=|>|maximum(?: of| is)?|limit:?)"
    r"\s*(\d{2,7})\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _OutputAdjustment:
    key: str
    cap: int
    explicit: bool
    cacheable: bool
    temporary: bool = False
    context_scoped: bool = False


def _estimate_input_tokens(request: CandidateRequest) -> int:
    canonical = getattr(request, "canonical_bytes", None)
    if callable(canonical):
        return max(2048, len(canonical()) // 3)
    chars = sum(len(m.content or "") for m in request.messages)
    chars += sum(
        len(tc.arguments or "")
        for m in request.messages
        for tc in (m.tool_calls or ())
    )
    chars += sum(
        len(t.name)
        + len(t.description or "")
        + len(json.dumps(t.parameters, ensure_ascii=False))
        for t in request.tools
    )
    return max(2048, chars // 3)


def _first_valid_limit(
    patterns: Sequence[re.Pattern[str]], message: str, cap: int
) -> int | None:
    for pattern in patterns:
        match = pattern.search(message)
        if match is None:
            continue
        limit = int(match.group(1))
        if 512 <= limit < cap:
            return limit
    return None


def _parse_400_output_adjustment(
    message: str, key: str, cap: int, *, protocol: str = "openai"
) -> _OutputAdjustment | None:
    lowered = message.lower()
    if not any(hint in lowered for hint in _BAD_REQUEST_HINTS):
        return None
    if not any(hint in lowered for hint in _TOKEN_400_HINTS):
        return None
    is_context = (
        any(hint in lowered for hint in _CONTEXT_OR_INPUT_HINTS)
        or bool(_PROMPT_NUM_RE.search(lowered))
        or bool(_PLUS_TOKENS_RE.search(lowered))
    )
    if is_context:
        # Per-request context+prompt overflow: may clamp once if the server
        # names a max_tokens ceiling, but never cache as a model output cap.
        scoped = _first_valid_limit((_TOKEN_SCOPED_LIMIT_RE,), message, cap)
        if scoped is None:
            return None
        return _OutputAdjustment(key, scoped, True, False, context_scoped=True)
    temporary = any(
        hint in lowered for hint in _TEMPORARY_CAP_HINTS
    ) or bool(_TEMPORARY_WORD_RE.search(lowered))
    if (
        protocol != "anthropic"
        and key == "max_tokens"
        and "max_completion_tokens" in lowered
        and ("unsupported" in lowered or "not supported" in lowered)
    ):
        return _OutputAdjustment(
            "max_completion_tokens", cap, True, not temporary, temporary
        )
    limit = _first_valid_limit(
        (_GT_LIMIT_RE, _RANGE_LIMIT_RE, _EXPLICIT_LIMIT_RE, _MAX_ALLOWED_RE),
        message,
        cap,
    )
    if limit is not None:
        # "capacity" with an explicit numeric ceiling is a hard model limit.
        explicit_tmp = (
            temporary and "capacity" not in lowered
        ) or any(
            hint in lowered
            for hint in _TEMPORARY_CAP_HINTS
            if hint != "capacity"
        ) or bool(_TEMPORARY_WORD_RE.search(lowered))
        return _OutputAdjustment(
            key, limit, True, not explicit_tmp, explicit_tmp
        )
    if cap > _MIN_OUTPUT_CAP:
        guessed = max(_MIN_OUTPUT_CAP, cap // 2)
        return _OutputAdjustment(key, guessed, False, False, temporary)
    return None


def _output_drop_keys(
    protocol: str,
    extra: Mapping[str, Any],
    *,
    switched_to_completion: bool,
) -> tuple[str, ...]:
    if protocol == "openai-responses":
        return tuple(k for k in _RESPONSES_LEGACY_TOKEN_KEYS if k not in extra)
    if (
        protocol == "openai"
        and switched_to_completion
        and "max_tokens" not in extra
    ):
        return ("max_tokens",)
    return ()


def _default_graph_alias(
    config: NikaConfig, catalog_store: ModelCatalogStore | None
) -> str:
    """Catalog default > explicit main > 'fast' > first configured model."""
    cat_default = (
        config.catalog_default or _catalog_default_alias(catalog_store)
    )
    if cat_default in config.models and cat_default:
        return cat_default
    main_explicit = _explicit_role_alias(config, "main")
    if main_explicit:
        return main_explicit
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
        if _graph is not None:
            self._role_explicit = self._graph.configured_aliases.get(
                specialist, ""
            )
        elif model_alias == DEFAULT_MODEL_ALIAS:
            self._role_explicit = ""
        else:
            self._role_explicit = model_alias
        self._route_store = route_store
        self._usage_recorder = usage_recorder
        self._daily_warn_usd = daily_warn_usd
        self._budget_alert = budget_alert
        self._extra_parameters = dict(extra_parameters or {})
        self._model_pinned = False
        self._param_overlays: OrderedDict[Any, ModelProvider] = OrderedDict()
        self._param_overlay_sources: dict[Any, ModelProvider] = {}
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
        auth_store: ChatGPTAuthStore | None = None,
    ) -> RoutingModelProvider:
        """Build a RoutingModelProvider for one specialist from NikaConfig."""
        home_dir = config.runtime.home_dir
        graph = _GraphState(
            models=dict(config.models),
            backends={},
            providers=dict(config.providers),
            env=env,
            factory=factory,
            catalog_store=catalog_store,
            remote_fetcher=remote_fetcher,
            configured_aliases={
                role: configured_model_alias(config, role)
                for role in {*config.specialists, "main", "dreaming"}
            },
            home_dir=home_dir,
            auth_store=auth_store,
        )
        backends: dict[str, ModelProvider] = {}
        for alias, m_entry in config.models.items():
            p_entry = config.providers.get(m_entry.provider)
            if p_entry is None:
                continue
            api_key = _provider_key_or_token(p_entry, graph)
            if not api_key:
                continue
            backends[alias] = _build_backend(
                p_entry,
                m_entry,
                api_key,
                factory,
                auth_store=(
                    _graph_auth_store(graph)
                    if _is_chatgpt_provider(p_entry)
                    else None
                ),
            )
        alias = configured_model_alias(config, specialist)
        main_alias = configured_model_alias(config, "main")
<<<<<<< HEAD
        default_alias = _default_graph_alias(config, catalog_store)
        roles = {*config.specialists, "main", "dreaming"}
        graph = _GraphState(
            models=dict(config.models),
            backends=backends,
            providers=dict(config.providers),
            env=env,
            factory=factory,
            catalog_store=catalog_store,
            remote_fetcher=remote_fetcher,
            default_alias=default_alias,
            base_default=main_alias,
            configured_aliases={
                role: _explicit_role_alias(config, role) for role in roles
            },
        )
=======
        graph.backends = backends
        graph.default_alias = main_alias
        graph.base_default = main_alias
>>>>>>> review/pr129-loop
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
            _graph=graph,
        )

    @property
    def home_dir(self) -> Path:
        if self._graph.home_dir is not None:
            return self._graph.home_dir
        if self._graph.catalog_store is not None:
            return self._graph.catalog_store.path.parent
        return Path("~/.nika").expanduser()

    @property
    def auth_store(self) -> ChatGPTAuthStore:
        return _graph_auth_store(self._graph)

    def chatgpt_login_manager(self) -> ChatGPTLoginManager:
        """Return the shared ChatGPT OAuth login state machine."""
        if self._graph.login_manager is None:
            self._graph.login_manager = ChatGPTLoginManager(
                self.auth_store,
                on_authenticated=self.ensure_chatgpt_provider,
            )
        return self._graph.login_manager

    @property
    def secrets_path(self) -> Path:
        return self.home_dir / "secrets.env"

    def configured_alias(self, specialist: str) -> str:
        """Resolve config-level model alias for a specialist role."""
        if specialist == self._specialist:
            return self._configured_binding()
        return (
            self._graph.configured_aliases.get(specialist, "")
            or self._graph.default_alias
        )

    def _clone(
        self,
        *,
        specialist: str,
        model_alias: str,
        role_explicit: str,
        route_store: ModelRouteStore | None,
        extra_parameters: Mapping[str, Any],
    ) -> RoutingModelProvider:
        cloned = RoutingModelProvider(
            models=self._models,
            backends=self._backends,
            specialist=specialist,
            model_alias=model_alias,
            usage_recorder=self._usage_recorder,
            daily_warn_usd=self._daily_warn_usd,
            budget_alert=self._budget_alert,
            route_store=route_store,
            extra_parameters=extra_parameters,
            _graph=self._graph,
        )
        cloned._role_explicit = role_explicit
        cloned._alerted_day = self._alerted_day
        cloned._model_pinned = self._model_pinned
        return cloned

    def for_specialist(
        self, specialist: str, model_alias: str | None = None
    ) -> RoutingModelProvider:
        """Reuse this provider graph with another specialist's model route."""
        if model_alias is None:
            explicit = self._graph.configured_aliases.get(specialist, "")
            fallback = explicit or self._graph.default_alias
        else:
            # Explicit programmatic view override (e.g. describe an alias).
            cleaned = model_alias.strip()
            explicit = cleaned
            fallback = cleaned or self._graph.default_alias
        return self._clone(
            specialist=specialist,
            model_alias=fallback,
            role_explicit=explicit,
            route_store=self._route_store,
            extra_parameters=self._extra_parameters,
        )

    def with_model(self, alias: str) -> RoutingModelProvider:
        """Pin one turn to alias without touching persisted route overrides."""
        cleaned = alias.strip()
        if cleaned not in self._backends:
            raise ValueError(f"unknown or unconfigured model alias '{alias}'")
        cloned = self._clone(
            specialist=self._specialist,
            model_alias=cleaned,
            role_explicit=self._role_explicit,
            route_store=None,
            extra_parameters=self._extra_parameters,
        )
        cloned._model_pinned = True
        return cloned

    def with_parameters(
        self, extra_parameters: Mapping[str, Any]
    ) -> RoutingModelProvider:
        """Clone route with merged OpenAI default_parameters (e.g. reasoning tier)."""
        merged = {**self._extra_parameters, **extra_parameters}
        return self._clone(
            specialist=self._specialist,
            model_alias=self._model_alias,
            role_explicit=self._role_explicit,
            route_store=self._route_store,
            extra_parameters=merged,
        )

    async def close_overlays(self) -> None:
        """Close only ephemeral parameter-overlay clients owned by this view."""
        for overlay in self._param_overlays.values():
            if overlay not in self._backends.values():
                await _close_one_backend(overlay)
        self._param_overlays.clear()
        self._param_overlay_sources.clear()

    def _configured_binding(self) -> str:
        return self._role_explicit

    def current_alias(self) -> str:
        """Resolve effective alias.

        Precedence: turn pin > persisted role route (model_routes.toml) >
        explicit role binding (config.toml) > catalog default. Global default
        changes never override explicit role bindings; deleted aliases fall
        through to the next usable layer immediately.
        """
        if self._model_pinned:
            return self._model_alias
        if self._route_store is not None:
            override = self._route_store.get(self._specialist)
            if override in self._backends:
                return override
        explicit = self._configured_binding()
        if explicit in self._models:
            return explicit
        if self._graph.default_alias in self._backends:
            return self._graph.default_alias
        if self._model_alias in self._models:
            return self._model_alias
        return next(iter(self._backends), self._model_alias)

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
<<<<<<< HEAD
            "configured_alias": self._configured_binding() or "default",
            "default_alias": self._graph.default_alias,
=======
            **_pricing_fields(entry),
>>>>>>> review/pr129-loop
            "available": [
                {
                    "alias": alias,
                    "model_id": m.model_id,
                    "vision": m.vision,
                    "fallback": m.fallback,
                    "context_window": m.context_window,
<<<<<<< HEAD
                    "max_output_tokens": m.max_output_tokens,
=======
                    **_pricing_fields(m),
>>>>>>> review/pr129-loop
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
        api_key = _provider_key_or_token(p_entry, self._graph)
        if not api_key:
            if _is_chatgpt_provider(p_entry):
                raise ValueError(
                    f"provider '{cleaned}' 尚未登录 ChatGPT，请先在设置中登录"
                )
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
                    "max_output_tokens": m.max_output_tokens,
                    "usable": alias in self._backends,
                    **_pricing_fields(m),
                }
                for alias, m in self._graph.models.items()
            ],
            "providers": [
                {
                    "name": p.name,
                    "protocol": p.protocol,
                    "base_url": p.base_url,
                    "has_api_key": bool(
                        _provider_key_or_token(p, self._graph)
                    ),
                    "auth": p.auth,
                }
                for p in self._graph.providers.values()
            ],
        }

<<<<<<< HEAD
    def _resolve_output_cap(
        self, alias: str, max_output_tokens: int | None
    ) -> int | None:
        """Preserve an existing cap when omitted on edit; <=0 clears it."""
        if max_output_tokens is None:
            existing = self._models.get(alias)
            return existing.max_output_tokens if existing is not None else None
        return max_output_tokens if max_output_tokens > 0 else None
=======
    @staticmethod
    def _resolve_rate(
        incoming: float | None,
        prior: float | None,
        default: float | None,
    ) -> float | None:
        if incoming is not None:
            if isinstance(incoming, bool) or not (
                incoming == incoming and abs(incoming) != float("inf")
            ):
                raise ValueError("invalid cost_per_1m")
            return max(0.0, float(incoming))
        return prior if prior is not None else default
    def _overlay_provider_names(self) -> set[str]:
        if self._graph.catalog_store is None:
            return set()
        return set(self._graph.catalog_store.load().providers)

    def list_providers(self) -> list[dict[str, Any]]:
        """Secret-safe provider inventory for the settings UI."""
        self._register_chatgpt_provider_if_connected()
        overlay_names = self._overlay_provider_names()
        out: list[dict[str, Any]] = []
        for p in self._graph.providers.values():
            is_chatgpt = _is_chatgpt_provider(p)
            has_key = bool(
                self._graph.env.get(p.api_key_env, "").strip()
            )
            connected = (
                self.auth_store.has_credentials() if is_chatgpt else has_key
            )
            out.append(
                {
                    "name": p.name,
                    "protocol": p.protocol,
                    "base_url": p.base_url,
                    "auth_mode": "chatgpt" if is_chatgpt else "api_key",
                    "has_api_key": has_key,
                    "connected": connected,
                    "source": (
                        "overlay" if p.name in overlay_names else "config"
                    ),
                    "editable": not is_chatgpt,
                }
            )
        return out

    async def _rebuild_provider_backends(self, provider_name: str) -> None:
        p_entry = self._graph.providers.get(provider_name)
        api_key = (
            _provider_key_or_token(p_entry, self._graph)
            if p_entry is not None
            else ""
        )
        store = (
            _graph_auth_store(self._graph)
            if p_entry is not None and _is_chatgpt_provider(p_entry)
            else None
        )
        for alias, m_entry in list(self._models.items()):
            if m_entry.provider != provider_name:
                continue
            old = self._backends.pop(alias, None)
            self._graph.upgraded_backends.pop(alias, None)
            if p_entry is not None and api_key:
                self._backends[alias] = _build_backend(
                    p_entry,
                    m_entry,
                    api_key,
                    self._graph.factory,
                    auth_store=store,
                )
            if old is not None:
                await _close_one_backend(old)

    async def upsert_provider(
        self,
        name: str,
        *,
        protocol: str = "",
        base_url: str = "",
        api_key: str | None = None,
        api_key_env: str | None = None,
        auth: str = "",
        timeout_seconds: float | None = None,
        parameters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Add or update a provider overlay + optional secret, hot-applied."""
        clean_name = name.strip()
        existing = self._graph.providers.get(clean_name)
        if not protocol:
            protocol = existing.protocol if existing is not None else "openai"
        if not base_url and existing is not None:
            base_url = existing.base_url
        if timeout_seconds is None:
            timeout_seconds = (
                existing.timeout_seconds if existing is not None else 90.0
            )
        if parameters is None:
            parameters = (
                dict(existing.parameters) if existing is not None else {}
            )
        env_key = (
            (api_key_env or "").strip()
            or (existing.api_key_env if existing is not None else "")
        )
        clean_auth = auth.strip().lower()
        if clean_auth != "chatgpt":
            if not env_key:
                slug = (
                    re.sub(r"[^A-Za-z0-9]+", "_", clean_name)
                    .strip("_")
                    .upper()
                )
                digest = hashlib.sha256(clean_name.encode("utf-8")).hexdigest()[
                    :8
                ]
                env_key = (
                    f"NIKA_PROVIDER_{slug or 'CUSTOM'}_{digest}_API_KEY"
                )
            if api_key is not None and api_key.strip():
                upsert_secret_env(self.secrets_path, env_key, api_key)
                self._graph.env = {
                    **self._graph.env,
                    env_key: api_key.strip(),
                }
        else:
            protocol = "openai-responses"
            base_url = base_url or OPENAI_API_BASE_URL
            env_key = ""
            parameters = {"store": False, **parameters}
        clean = validate_catalog_provider(
            CatalogProviderEntry(
                name=clean_name,
                protocol=protocol,
                base_url=base_url,
                api_key_env=env_key,
                auth=clean_auth,
                timeout_seconds=timeout_seconds,
                parameters=parameters,
            )
        )
        if self._graph.catalog_store is not None:
            self._graph.catalog_store.upsert_provider(clean)
        self._graph.providers[clean.name] = ProviderEntry(
            name=clean.name,
            protocol=_canonical_protocol(clean.protocol),
            base_url=clean.base_url,
            api_key_env=clean.api_key_env,
            timeout_seconds=clean.timeout_seconds,
            parameters=dict(clean.parameters),
            auth=clean.auth,
        )
        await self._rebuild_provider_backends(clean.name)
        return next(
            item
            for item in self.list_providers()
            if item["name"] == clean.name
        )

    async def remove_provider(self, name: str) -> None:
        cleaned = name.strip()
        used_by = sorted(
            alias
            for alias, m in self._models.items()
            if m.provider == cleaned
        )
        if used_by:
            raise ValueError(
                f"provider '{cleaned}' 仍被模型 {', '.join(used_by)} "
                "使用，请先删除或修改这些模型"
            )
        if cleaned not in self._overlay_provider_names():
            raise ValueError(
                f"provider '{cleaned}' 不是用户添加的连接，无法在此删除"
            )
        if self._graph.catalog_store is not None:
            self._graph.catalog_store.remove_provider(cleaned)
        self._graph.providers.pop(cleaned, None)

    def _chatgpt_oauth_provider_name(self) -> str:
        for p in self._graph.providers.values():
            if _is_chatgpt_provider(p):
                return p.name
        candidate = "chatgpt"
        suffix = 0
        while candidate in self._graph.providers:
            suffix += 1
            candidate = (
                "chatgpt-oauth" if suffix == 1 else f"chatgpt-oauth-{suffix}"
            )
        return candidate

    def _register_chatgpt_provider_if_connected(self) -> str:
        """Idempotently ensure an OAuth provider exists once credentials exist."""
        for p in self._graph.providers.values():
            if _is_chatgpt_provider(p):
                return p.name
        if not self.auth_store.has_credentials():
            return ""
        name = self._chatgpt_oauth_provider_name()
        entry = CatalogProviderEntry(
            name=name,
            protocol="openai-responses",
            base_url=OPENAI_API_BASE_URL,
            api_key_env="",
            auth="chatgpt",
            timeout_seconds=120.0,
            parameters={"store": False},
        )
        if self._graph.catalog_store is not None:
            self._graph.catalog_store.upsert_provider(entry)
        p_entry = ProviderEntry(
            name=name,
            protocol="openai-responses",
            base_url=OPENAI_API_BASE_URL,
            api_key_env="",
            timeout_seconds=120.0,
            parameters={"store": False},
            auth="chatgpt",
        )
        self._graph.providers[name] = p_entry
        token = _provider_key_or_token(p_entry, self._graph)
        for alias, m_entry in self._models.items():
            if m_entry.provider == name and alias not in self._backends and token:
                self._backends[alias] = _build_backend(
                    p_entry,
                    m_entry,
                    token,
                    self._graph.factory,
                    auth_store=self.auth_store,
                )
        return name

    async def ensure_chatgpt_provider(self) -> None:
        """Register the ChatGPT OAuth provider without clobbering API keys."""
        existing_name = self._register_chatgpt_provider_if_connected()
        if existing_name:
            await self._rebuild_provider_backends(existing_name)
            return
        await self.upsert_provider(
            self._chatgpt_oauth_provider_name(),
            protocol="openai-responses",
            base_url=OPENAI_API_BASE_URL,
            auth="chatgpt",
            timeout_seconds=120.0,
            parameters={"store": False},
        )
>>>>>>> review/pr129-loop

    async def upsert_model(
        self,
        alias: str,
        *,
        model_id: str,
        provider: str = "",
        vision: bool = False,
        fallback: str = "",
        input_cost_per_1m: float | None = None,
        output_cost_per_1m: float | None = None,
        cached_input_cost_per_1m: float | None = None,
        context_window: int = DEFAULT_CONTEXT_WINDOW,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
<<<<<<< HEAD
        """Add or update a model alias live across all specialists."""
        cap = self._resolve_output_cap(alias.strip(), max_output_tokens)
=======
        """Add or update a model alias live, preserving omitted pricing."""
        prior = self._models.get(alias.strip())
        prior_in = prior.input_cost_per_1m if prior is not None else None
        prior_out = prior.output_cost_per_1m if prior is not None else None
        prior_cached = (
            prior.cached_input_cost_per_1m if prior is not None else None
        )
        resolved_in = self._resolve_rate(
            input_cost_per_1m, prior_in, 0.0
        )
        resolved_out = self._resolve_rate(
            output_cost_per_1m, prior_out, 0.0
        )
        resolved_cached = self._resolve_rate(
            cached_input_cost_per_1m, prior_cached, None
        )
        assert resolved_in is not None and resolved_out is not None
>>>>>>> review/pr129-loop
        clean = validate_catalog_entry(
            CatalogEntry(
                alias=alias,
                provider=provider.strip() or self._default_provider_name(),
                model_id=model_id,
                fallback=fallback,
                vision=vision,
                input_cost_per_1m=resolved_in,
                output_cost_per_1m=resolved_out,
                context_window=context_window,
                max_output_tokens=cap,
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
<<<<<<< HEAD
            max_output_tokens=clean.max_output_tokens,
=======
            cached_input_cost_per_1m=resolved_cached,
>>>>>>> review/pr129-loop
        )
        backend = _build_backend(
            p_entry,
            entry,
            api_key,
            self._graph.factory,
            auth_store=(
                _graph_auth_store(self._graph)
                if _is_chatgpt_provider(p_entry)
                else None
            ),
        )
        old = self._backends.get(clean.alias)
        self._graph.upgraded_backends.pop(clean.alias, None)
        self._models[clean.alias] = entry
        self._backends[clean.alias] = backend
        pricing_patch: dict[str, float | None] = {}
        if input_cost_per_1m is not None:
            pricing_patch["input_cost_per_1m"] = resolved_in
        if output_cost_per_1m is not None:
            pricing_patch["output_cost_per_1m"] = resolved_out
        if cached_input_cost_per_1m is not None:
            pricing_patch["cached_input_cost_per_1m"] = resolved_cached
        if pricing_patch:
            merged = dict(self._graph.catalog_pricing.get(clean.alias, {}))
            merged.update(pricing_patch)
            self._graph.catalog_pricing[clean.alias] = merged
        if self._graph.catalog_store is not None:
            self._graph.catalog_store.upsert(clean)
            _sync_catalog_pricing(
                self._graph.catalog_store, self._graph.catalog_pricing
            )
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
        self._graph.catalog_pricing.pop(cleaned, None)
        old = self._backends.pop(cleaned, None)
        self._graph.upgraded_backends.pop(cleaned, None)
        if self._graph.default_alias == cleaned:
            main_pin = self._graph.configured_aliases.get("main", "")
            if main_pin in self._backends:
                self._graph.default_alias = main_pin
            elif DEFAULT_MODEL_ALIAS in self._backends:
                self._graph.default_alias = DEFAULT_MODEL_ALIAS
            else:
                self._graph.default_alias = next(iter(self._backends), "")
        if self._graph.catalog_store is not None:
            self._graph.catalog_store.remove(cleaned)
            _sync_catalog_pricing(
                self._graph.catalog_store, self._graph.catalog_pricing
            )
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
            _sync_catalog_pricing(
                self._graph.catalog_store, self._graph.catalog_pricing
            )
        return self.catalog_info()

    async def fetch_remote_models_detailed(
        self, provider: str = ""
    ) -> list[dict[str, Any]]:
        """Fetch live remote models with display/context/vision metadata."""
        cleaned = provider.strip()
        named = self._graph.providers.get(cleaned) if cleaned else None
        if cleaned == "chatgpt" and (
            named is None or _is_chatgpt_provider(named)
        ):
            details = await fetch_chatgpt_models(self.auth_store)
            return [d.to_dict() for d in details]
        p_entry, api_key = self._provider_and_key(cleaned)
        if _is_chatgpt_provider(p_entry):
            details = await fetch_chatgpt_models(
                self.auth_store, base_url=p_entry.base_url
            )
            return [d.to_dict() for d in details]
        raw = await self._graph.remote_fetcher(p_entry, api_key)
        known = {
            m.model_id: m
            for m in self._models.values()
            if m.provider == p_entry.name
        }
        out: list[dict[str, Any]] = []
        for model_id in sorted({m.strip() for m in raw if m.strip()}):
            existing = known.get(model_id)
            out.append(
                {
                    "id": model_id,
                    "display_name": model_id,
                    "context_window": (
                        existing.context_window if existing is not None else None
                    ),
                    "vision": bool(existing and existing.vision),
                }
            )
        return out

    async def fetch_remote_models(self, provider: str = "") -> list[str]:
        """Fetch live model IDs from the configured provider gateway."""
        details = await self.fetch_remote_models_detailed(provider)
        return [str(d["id"]) for d in details]

    async def test_model(self, alias: str) -> dict[str, Any]:
        """Send a minimal connectivity probe to one configured model alias."""
        cleaned = alias.strip()
        m_entry = self._models.get(cleaned)
        if m_entry is None:
            raise ValueError(f"unknown model alias '{alias}'")
        if cleaned not in self._backends:
            raise ValueError(
                f"模型 '{cleaned}' 所属的连接尚未配置凭证或登录"
            )
        token_param: dict[str, Any] = {}
        if not _is_chatgpt_backend(self._backends[cleaned]):
            token_param = (
                {"max_output_tokens": 16}
                if self._backend_protocol(self._backends[cleaned])
                == "openai-responses"
                else {"max_tokens": 16}
            )
        probe = self.with_model(cleaned).with_parameters(token_param)
        req = CandidateRequest(
            session_id="model-connectivity-test",
            turn=1,
            step=1,
            messages=(Message(role="user", content="Reply with: ok"),),
            tools=(),
        )
        started = time.perf_counter()
        try:
            await probe.complete(req, attempt=1, cancel=asyncio.Event())
        except (ProviderError, ChatGPTAuthError) as exc:
            p_entry = self._graph.providers.get(m_entry.provider)
            raw = str(exc)
            code = getattr(exc, "code", "") or ""
            status = int(code) if str(code).isdigit() else 0
            message = (
                translate_chatgpt_error(status, raw)
                if p_entry is not None and _is_chatgpt_provider(p_entry)
                else redact_error_text(raw)
            )
            return {"ok": False, "error": message}
        except Exception as exc:
            return {"ok": False, "error": redact_error_text(str(exc))}
        finally:
            await probe.close_overlays()
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        return {"ok": True, "latency_ms": latency_ms}

    def routes_info(self, roles: Sequence[str]) -> list[dict[str, Any]]:
        """Describe per-specialist model overrides and effective aliases."""
        routes = (
            self._route_store.all() if self._route_store is not None else {}
        )
        default_alias = self._graph.default_alias
        base_default = self._graph.base_default
        out: list[dict[str, Any]] = []
        for role in roles:
            configured = self.configured_alias(role)
            override = routes.get(role, "")
            if override in self._backends:
                effective = override
            elif configured != base_default:
                effective = configured
            elif default_alias in self._backends:
                effective = default_alias
            else:
                effective = configured
            entry = self._models.get(effective)
            out.append(
                {
                    "specialist": role,
                    "alias": override,
                    "configured_alias": configured,
                    "effective_alias": effective,
                    "model_id": entry.model_id if entry is not None else "",
                }
            )
        return out

    def set_specialist_route(
        self, specialist: str, alias: str, roles: Sequence[str]
    ) -> list[dict[str, Any]]:
        cleaned_role = specialist.strip()
        if not cleaned_role:
            raise ValueError("specialist must be non-empty")
        view = self.for_specialist(
            cleaned_role, self.configured_alias(cleaned_role)
        )
        view.switch_model(alias)
        return self.routes_info(roles)

    def has_usable_backend(self) -> bool:
        """Return whether this specialist has a callable model/backend chain."""
        return bool(self._fallback_chain())

    async def close(self) -> None:
        """Close each distinct backend and overlay client in this graph."""
        await self.close_overlays()
        seen: set[int] = set()
        backends = (
            *self._backends.values(),
            *self._graph.upgraded_backends.values(),
        )
        for backend in backends:
            if id(backend) in seen:
                continue
            seen.add(id(backend))
            await _close_one_backend(backend)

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

    def _usage_context_fields(
        self, session_id: str
    ) -> tuple[str, str, str, str, str]:
        thread_key, task_id, watch_id = USAGE_LINEAGE.get()
        extra = USAGE_CONTEXT.get() or {}
        sid = str(extra.get("session_id") or session_id or "")
        purpose = str(extra.get("purpose") or "inference").strip()
        return thread_key, task_id, watch_id, sid, purpose or "inference"

    async def _record_usage(
        self,
        model: ModelEntry,
        response: ModelResponse,
        *,
        backend: ModelProvider | None = None,
        session_id: str = "",
        ttft_ms: float = 0.0,
        latency_ms: float = 0.0,
    ) -> None:
        if self._usage_recorder is None or response.usage is None:
            return
        usage = response.usage
        thread_key, task_id, watch_id, sid, purpose = (
            self._usage_context_fields(session_id)
        )
        protocol = (
            self._backend_protocol(backend)
            if backend is not None
            else self._protocol_for_model(model)
        )
        raw_in = max(0, int(usage.input_tokens or 0))
        cached = max(0, int(usage.cached_input_tokens or 0))
        total_in = raw_in + cached if protocol == "anthropic" else raw_in
        ev = UsageEvent(
            specialist=self._specialist,
            provider_name=model.provider,
            model_id=model.model_id,
            input_tokens=total_in,
            output_tokens=max(0, int(usage.output_tokens or 0)),
            cached_tokens=cached,
            est_cost_usd=estimate_cost_usd(model, usage, protocol=protocol),
            thread_key=thread_key,
            task_id=task_id,
            watch_id=watch_id,
            session_id=sid,
            purpose=purpose,
            status="success",
            ttft_ms=max(0.0, float(ttft_ms)),
            latency_ms=max(0.0, float(latency_ms)),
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

    def _protocol_for_model(self, model: ModelEntry) -> str:
        backend = self._backends.get(model.alias)
        if backend is not None:
            return self._backend_protocol(backend)
        entry = self._graph.providers.get(model.provider)
        return (
            _canonical_protocol(entry.protocol)
            if entry is not None
            else "openai"
        )

    async def _record_failure(
        self,
        model: ModelEntry,
        *,
        session_id: str,
        latency_ms: float,
        error_kind: str,
    ) -> None:
        if self._usage_recorder is None:
            return
        thread_key, task_id, watch_id, sid, purpose = (
            self._usage_context_fields(session_id)
        )
        ev = UsageEvent(
            specialist=self._specialist,
            provider_name=model.provider,
            model_id=model.model_id,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
            est_cost_usd=0.0,
            thread_key=thread_key,
            task_id=task_id,
            watch_id=watch_id,
            session_id=sid,
            purpose=purpose,
            status="error",
            error_kind=error_kind,
            latency_ms=max(0.0, float(latency_ms)),
        )
        try:
            await self._usage_recorder(ev)
        except Exception:  # noqa: BLE001
            logger.debug("Failed to record provider error usage", exc_info=True)

    _backend_protocol = staticmethod(_backend_protocol)

    def _backend_base_url(self, backend: ModelProvider) -> str:
        if isinstance(backend, VisionModelProvider):
            return backend._base_url
        return str(getattr(backend, "base_url", ""))

    def _route_cache_key(
        self, backend: ModelProvider, model: ModelEntry
    ) -> tuple[str, str]:
        return (
            self._backend_base_url(backend) or model.provider,
            model.model_id,
        )

    def _responses_backend_for(
        self, alias: str, model: ModelEntry, backend: ModelProvider
    ) -> ModelProvider:
        if self._backend_protocol(backend) != "openai":
            return backend
        key = self._route_cache_key(backend, model)
        if key not in self._graph.responses_routes:
            return backend
        upgraded = self._graph.upgraded_backends.get(alias)
        if upgraded is not None:
            return upgraded
        return self._upgrade_backend(alias, model, backend) or backend

    def _upgrade_backend(
        self, alias: str, model: ModelEntry, backend: ModelProvider
    ) -> ModelProvider | None:
        _sync_injected_client(backend)
        upgraded = _build_responses_backend(backend, model)
        if upgraded is None:
            return None
        self._graph.responses_routes.add(self._route_cache_key(backend, model))
        self._graph.upgraded_backends[alias] = upgraded
        logger.info(
            "model %r on %s rejected chat_completions; using Responses API",
            model.model_id,
            self._backend_base_url(backend),
        )
        return upgraded

    def _discard_upgraded_backend(
        self, alias: str, model: ModelEntry, backend: ModelProvider
    ) -> None:
        self._graph.responses_routes.discard(
            self._route_cache_key(backend, model)
        )
        self._graph.upgraded_backends.pop(alias, None)

    async def _retry_with_responses(
        self,
        alias: str,
        model: ModelEntry,
        backend: ModelProvider,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
        cause: ProviderError,
    ) -> ModelResponse:
        upgraded = self._upgrade_backend(alias, model, backend)
        if upgraded is None:
            raise cause
        try:
            return await self._invoke(
                model,
                upgraded,
                request,
                attempt=attempt,
                cancel=cancel,
                emit=emit,
                alias=alias,
            )
        except ProviderError as retry_exc:
            if not _is_responses_endpoint_unusable(retry_exc):
                raise
            self._discard_upgraded_backend(alias, model, backend)
            raise ProviderError(
                f"chat_completions route unsupported for "
                f"'{model.model_id}', and Responses fallback failed: "
                f"{retry_exc}",
                retryable=cause.retryable or retry_exc.retryable,
                code=retry_exc.code,
                retry_after_seconds=retry_exc.retry_after_seconds,
            ) from retry_exc

    def _limit_cache_key(
        self, backend: ModelProvider, model: ModelEntry
    ) -> tuple[str, str, str]:
        return (
            self._backend_protocol(backend),
            self._backend_base_url(backend),
            model.model_id,
        )

    def _learned_output_limit(
        self, backend: ModelProvider, model: ModelEntry
    ) -> tuple[str, int] | None:
        cache_key = self._limit_cache_key(backend, model)
        learned = self._graph.learned_output_limits.get(cache_key)
        if learned is None:
            return None
        expiry = self._graph.learned_output_limit_expiry.get(cache_key)
        if expiry is not None and time.monotonic() >= expiry:
            self._graph.learned_output_limits.pop(cache_key, None)
            self._graph.learned_output_limit_expiry.pop(cache_key, None)
            return None
        return learned

    def _configured_token_cap(
        self,
        model: ModelEntry,
        backend: ModelProvider,
        protocol: str,
        default_cap: int,
    ) -> tuple[str, int] | None:
        sources: list[Mapping[str, Any]] = [self._extra_parameters]
        entry = self._graph.providers.get(model.provider)
        if entry is not None:
            sources.append(entry.parameters)
        raw_params = getattr(backend, "default_parameters", None)
        if isinstance(raw_params, Mapping):
            sources.append(raw_params)
        if isinstance(backend, VisionModelProvider):
            inner_params = getattr(backend._inner, "default_parameters", None)
            if isinstance(inner_params, Mapping):
                sources.append(inner_params)
        default_key = (
            "max_output_tokens"
            if protocol == "openai-responses"
            else "max_tokens"
        )
        for idx, source in enumerate(sources):
            for key in _TOKEN_PARAM_KEYS:
                if protocol == "anthropic" and key != "max_tokens":
                    continue
                if protocol == "openai" and key == "max_output_tokens":
                    continue
                raw = source.get(key)
                if not isinstance(raw, int) or isinstance(raw, bool) or raw < 1:
                    continue
                # Factory-injected default budget is not a user override.
                is_backend_default = (
                    idx >= 2
                    and key == default_key
                    and (entry is None or default_key not in entry.parameters)
                    and raw == default_cap
                )
                if not is_backend_default:
                    return (
                        "max_output_tokens"
                        if protocol == "openai-responses"
                        else key,
                        raw,
                    )
        return None

    def _output_budget_params(
        self,
        model: ModelEntry,
        backend: ModelProvider,
        request: CandidateRequest,
    ) -> dict[str, Any]:
        if _is_chatgpt_backend(backend):
            return {}
        protocol = self._backend_protocol(backend)
        default_cap = model.max_output_tokens or default_max_output_tokens(
            model.context_window
        )
        learned = self._learned_output_limit(backend, model)
        configured = self._configured_token_cap(
            model, backend, protocol, default_cap
        )
        if configured is not None:
            key, cap = configured
        elif learned is not None:
            key, cap = learned
        else:
            key, cap = (
                "max_output_tokens"
                if protocol == "openai-responses"
                else "max_tokens",
                default_cap,
            )
        if protocol == "anthropic":
            key = "max_tokens"
        elif protocol == "openai-responses":
            key = "max_output_tokens"
        est_in = _estimate_input_tokens(request)
        raw_remaining = model.context_window - est_in - 512
        bucketed = (raw_remaining // _REMAINING_TOKEN_BUCKET) * (
            _REMAINING_TOKEN_BUCKET
        )
        remaining = max(_MIN_OUTPUT_CAP, bucketed)
        return {key: min(cap, remaining)}

    def _target_with_params(
        self,
        backend: ModelProvider,
        params: Mapping[str, Any],
        *,
        drop: tuple[str, ...] = (),
    ) -> ModelProvider:
        merged = _strip_reserved_transport_keys(
            {**params, **self._extra_parameters}
        )
        if self._backend_protocol(backend) == "openai-responses":
            merged = _normalize_responses_params(merged)
        if not drop and _params_already_applied(backend, merged):
            return backend
        if not merged and not drop:
            return backend
        fingerprint = json.dumps(merged, sort_keys=True, default=str)
        cache_id = (id(backend), fingerprint, drop)
        cached = self._param_overlays.get(cache_id)
        if cached is not None:
            self._param_overlays.move_to_end(cache_id)
            return cached
        created = self._overlay_backend(backend, merged, drop)
        if created is not backend:
            self._param_overlays[cache_id] = created
            self._param_overlay_sources[cache_id] = backend
            while len(self._param_overlays) > _OVERLAY_CACHE_MAX:
                old_id, _ = self._param_overlays.popitem(last=False)
                self._param_overlay_sources.pop(old_id, None)
        return created

    @staticmethod
    def _overlay_backend(
        backend: ModelProvider,
        merged: Mapping[str, Any],
        drop: tuple[str, ...],
    ) -> ModelProvider:
        return _clone_provider_with_params(backend, merged, drop=drop)

    @staticmethod
    def _wrap_ttft_emit(
        request: CandidateRequest,
        emit: Callable[[Mapping[str, Any]], None],
    ) -> Callable[[Mapping[str, Any]], None]:
        sid = request.session_id
        turn = request.turn
        step = request.step
        if not sid:
            return emit
        req_bytes = sum(
            96
            + len(m.content.encode("utf-8"))
            + sum(
                72
                + len(c.name.encode("utf-8"))
                + len(c.arguments.encode("utf-8"))
                + len(c.call_id.encode("utf-8"))
                for c in m.tool_calls
            )
            for m in request.messages
            if m.role != "system"
        )
        CONTEXT_METERS.record_invoke_start(
            sid, turn, step, surface_bytes=req_bytes
        )
        seen = False

        def _timed_emit(chunk: Mapping[str, Any]) -> None:
            nonlocal seen
            if not seen:
                channel = chunk.get("channel", "content")
                visible = (
                    bool(chunk.get("delta"))
                    if channel in ("content", "refusal")
                    else channel == "tool_call"
                    and bool(
                        chunk.get("name_delta")
                        or chunk.get("arguments_delta")
                    )
                )
                if visible:
                    seen = True
                    CONTEXT_METERS.record_first_chunk(sid, turn, step)
            emit(chunk)

        return _timed_emit

    async def _call_target(
        self,
        target: ModelProvider,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        request = _adapt_request_for_protocol(target, request)
        if emit is not None and hasattr(target, "complete_with_preview"):
            preview_fn = target.complete_with_preview
            timed_emit = self._wrap_ttft_emit(request, emit)
            res: ModelResponse = await preview_fn(
                request, attempt=attempt, cancel=cancel, emit=timed_emit
            )
            return res
        return await target.complete(request, attempt=attempt, cancel=cancel)

    def _record_retry_output_limit(
        self,
        backend: ModelProvider,
        model: ModelEntry,
        retry_exc: ProviderError,
        first: _OutputAdjustment,
        protocol: str,
    ) -> None:
        if retry_exc.partial_output:
            return
        second = _parse_400_output_adjustment(
            str(retry_exc), first.key, first.cap, protocol=protocol
        )
        if (
            second is None
            or second.context_scoped
            or second.temporary
            or second.key != first.key
        ):
            return
        # Retry still hit a pure output-token 400 (not context/temporary):
        # persist the tighter cap so later turns skip the double-400 retry.
        if first.explicit and not second.explicit:
            return
        learned_cap = min(first.cap, second.cap)
        cache_key = self._limit_cache_key(backend, model)
        existing = self._learned_output_limit(backend, model)
        if existing is not None and existing[0] == second.key:
            learned_cap = min(learned_cap, existing[1])
        self._graph.learned_output_limits[cache_key] = (
            second.key,
            max(_MIN_OUTPUT_CAP, learned_cap),
        )
        if second.explicit:
            self._graph.learned_output_limit_expiry.pop(cache_key, None)
        else:
            self._graph.learned_output_limit_expiry[cache_key] = (
                time.monotonic() + _GUESSED_LIMIT_TTL_SECONDS
            )

    async def _invoke(
        self,
        model: ModelEntry,
        backend: ModelProvider,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
        alias: str = "",
    ) -> ModelResponse:
        _sync_injected_client(backend)
        protocol = self._backend_protocol(backend)
        budget = self._output_budget_params(model, backend, request)
        drop = _output_drop_keys(
            protocol,
            self._extra_parameters,
            switched_to_completion="max_completion_tokens" in budget,
        )
        target = self._target_with_params(backend, budget, drop=drop)
        try:
            raw_res = await self._call_target(
                target,
                request,
                attempt=attempt,
                cancel=cancel,
                emit=emit,
            )
            return _tag_usage_protocol(raw_res, protocol)
        except ProviderError as exc:
            if exc.partial_output:
                raise
            if (
                protocol == "openai"
                and not cancel.is_set()
                and _is_chat_completions_route_unsupported(exc)
            ):
                return await self._retry_with_responses(
                    alias or model.alias,
                    model,
                    backend,
                    request,
                    attempt=attempt,
                    cancel=cancel,
                    emit=emit,
                    cause=exc,
                )
            if _is_reasoning_param_400(exc):
                return await self._retry_without_reasoning(
                    backend,
                    budget,
                    drop,
                    request,
                    attempt=attempt,
                    cancel=cancel,
                    emit=emit,
                )
            return await self._retry_with_adjusted_budget(
                model,
                backend,
                request,
                budget,
                protocol=protocol,
                exc=exc,
                attempt=attempt,
                cancel=cancel,
                emit=emit,
            )

    async def _retry_without_reasoning(
        self,
        backend: ModelProvider,
        budget: Mapping[str, Any],
        drop: tuple[str, ...],
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        stripped = {
            k: v
            for k, v in request.parameters.items()
            if k not in _REASONING_PARAM_KEYS
        }
        fallback_target = self._target_with_params(
            backend,
            budget,
            drop=(*drop, *_REASONING_PARAM_KEYS),
        )
        return await self._call_target(
            fallback_target,
            replace(request, parameters=stripped),
            attempt=attempt,
            cancel=cancel,
            emit=emit,
        )

    async def _retry_with_adjusted_budget(
        self,
        model: ModelEntry,
        backend: ModelProvider,
        request: CandidateRequest,
        budget: Mapping[str, Any],
        *,
        protocol: str,
        exc: ProviderError,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        if len(budget) != 1:
            raise exc
        key, cap = next(iter(budget.items()))
        adjusted = _parse_400_output_adjustment(
            str(exc), key, cap, protocol=protocol
        )
        if adjusted is None:
            raise exc
        drop = _output_drop_keys(
            protocol,
            self._extra_parameters,
            switched_to_completion=adjusted.key != key,
        )
        retry_target = self._target_with_params(
            backend, {adjusted.key: adjusted.cap}, drop=drop
        )
        try:
            res = await self._call_target(
                retry_target,
                request,
                attempt=attempt,
                cancel=cancel,
                emit=emit,
            )
        except ProviderError as retry_exc:
            self._record_retry_output_limit(
                backend, model, retry_exc, adjusted, protocol
            )
            raise
        if adjusted.cacheable:
            cache_key = self._limit_cache_key(backend, model)
            self._graph.learned_output_limits[cache_key] = (
                adjusted.key,
                adjusted.cap,
            )
            self._graph.learned_output_limit_expiry.pop(cache_key, None)
        return _tag_usage_protocol(res, protocol)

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
        for idx, (alias, model, backend) in enumerate(chain):
            t0 = time.monotonic()
            try:
                effective = self._responses_backend_for(alias, model, backend)
                resp = await self._invoke(
                    model,
                    effective,
                    request,
                    attempt=attempt,
                    cancel=cancel,
                    emit=emit,
                    alias=alias,
                )
                latency_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
                step_ttft, _turn_ttft = CONTEXT_METERS.ttft_for(
                    request.session_id, request.turn, request.step
                )
                await self._record_usage(
                    model,
                    resp,
                    backend=backend,
                    session_id=request.session_id,
                    ttft_ms=float(step_ttft or 0.0),
                    latency_ms=latency_ms,
                )
                return resp
            except ProviderError as exc:
                latency_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
                await self._record_failure(
                    model,
                    session_id=request.session_id,
                    latency_ms=latency_ms,
                    error_kind=_classify_provider_error(exc),
                )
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
        if (
            path.stat().st_size > _VISION_MAX_IMAGE_BYTES
            or not path.is_file()
        ):
            return None
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        return None
    media = mime.strip() or "image/png"
    return media, encoded


def _load_image_candidates(
    candidates: Sequence[tuple[str, str]],
) -> list[tuple[str, str]]:
    images: list[tuple[str, str]] = []
    for mime, raw_path in candidates[:4]:
        loaded = _read_image_data(mime, raw_path)
        if loaded is not None:
            images.append(loaded)
    return images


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


def _responses_vision_input(
    request: CandidateRequest, target_idx: int, images: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    items = OpenAIResponsesProvider._input_items(request.messages[:target_idx])
    msg = request.messages[target_idx]
    parts: list[dict[str, Any]] = [{"type": "input_text", "text": msg.content}]
    for media, b64 in images:
        parts.append(
            {
                "type": "input_image",
                "image_url": f"data:{media};base64,{b64}",
            }
        )
    items.append({"role": msg.role, "content": parts})
    items.extend(
        OpenAIResponsesProvider._input_items(request.messages[target_idx + 1 :])
    )
    return items


def _responses_tools(request: CandidateRequest) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": t.name,
            "description": t.description,
            "parameters": dict(t.parameters),
        }
        for t in request.tools
    ]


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
    prompt_details = raw.get("prompt_tokens_details") or {}
    input_details = raw.get("input_tokens_details") or {}
    cached = (
        prompt_details.get("cached_tokens")
        if isinstance(prompt_details, Mapping)
        else None
    )
    if cached is None and isinstance(input_details, Mapping):
        cached = input_details.get("cached_tokens")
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


def _parse_responses_vision(data: Mapping[str, Any]) -> ModelResponse:
    from nextloop import FinishReason, ToolCall

    if "output" not in data and "status" not in data:
        raise ProviderError(
            "OpenAI Responses vision payload missing output",
            retryable=False,
        )
    status = str(data.get("status") or "")
    if status in ("failed", "cancelled"):
        err = data.get("error")
        detail = (
            str(err.get("message") or err.get("code") or err)
            if isinstance(err, Mapping)
            else str(err or "")
        )
        err_code = (
            str(err.get("code") or "").lower()
            if isinstance(err, Mapping)
            else ""
        )
        non_retryable = {
            "invalid_request_error",
            "invalid_api_key",
            "content_policy_violation",
            "context_length_exceeded",
            "model_not_found",
        }
        retryable = status == "failed" and err_code not in non_retryable
        raise ProviderError(
            f"OpenAI Responses vision {status}: {detail[:512]}",
            retryable=retryable,
        )
    texts: list[str] = []
    refusals: list[str] = []
    reasoning: list[str] = []
    calls: list[ToolCall] = []
    for item in data.get("output") or []:
        if not isinstance(item, Mapping):
            continue
        item_type = item.get("type")
        if item_type == "message":
            for part in item.get("content") or []:
                if not isinstance(part, Mapping):
                    continue
                if part.get("type") == "output_text":
                    texts.append(str(part.get("text") or ""))
                elif part.get("type") == "refusal":
                    refusals.append(str(part.get("refusal") or ""))
        elif item_type == "function_call":
            if item.get("status") == "incomplete":
                continue
            calls.append(
                ToolCall(
                    call_id=str(item.get("call_id") or item.get("id") or ""),
                    name=str(item.get("name") or ""),
                    arguments=str(item.get("arguments") or ""),
                )
            )
        elif item_type == "reasoning":
            for part in item.get("summary") or []:
                if isinstance(part, Mapping) and part.get("text"):
                    reasoning.append(str(part["text"]))
    if status == "incomplete":
        details = data.get("incomplete_details") or {}
        reason = (
            FinishReason.CONTENT_FILTER
            if isinstance(details, Mapping)
            and details.get("reason") == "content_filter"
            else FinishReason.LENGTH
        )
    elif calls:
        reason = FinishReason.TOOL_CALLS
    else:
        reason = FinishReason.STOP
    provider_data: dict[str, Any] = {}
    if reasoning:
        provider_data["reasoning_summary"] = "".join(reasoning)
    return ModelResponse(
        content="".join(texts),
        refusal="".join(refusals) or None,
        tool_calls=tuple(calls),
        finish_reason=reason,
        usage=_vision_usage(data.get("usage")),
        provider_data=provider_data,
    )


def _parse_vision_response(
    protocol: str, data: Mapping[str, Any]
) -> ModelResponse:
    proto = _canonical_protocol(protocol)
    if proto == "anthropic":
        return _parse_anthropic_vision(data)
    if proto == "openai-responses":
        return _parse_responses_vision(data)
    if proto == "openai":
        return _parse_openai_vision(data)
    raise ValueError(f"unsupported provider protocol: {protocol!r}")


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
        self._protocol = _canonical_protocol(protocol)
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model_id = model_id
        self._http = http
        params = dict(default_parameters or {})
        if self._protocol == "openai-responses":
            params = _normalize_responses_params(params)
            if "max_output_tokens" not in params:
                params = {"max_output_tokens": DEFAULT_MAX_TOKENS, **params}
        elif self._protocol == "anthropic":
            params = {"max_tokens": DEFAULT_MAX_TOKENS, **params}
        elif not any(k in params for k in _TOKEN_PARAM_KEYS):
            params = {"max_tokens": DEFAULT_MAX_TOKENS, **params}
        self.default_parameters: dict[str, Any] = params

    @staticmethod
    async def _extract_images(
        request: CandidateRequest,
    ) -> tuple[int, list[tuple[str, str]]]:
        for idx in range(len(request.messages) - 1, -1, -1):
            msg = request.messages[idx]
            if msg.role != "user" or not msg.content:
                continue
            candidates = [
                (match.group(1), match.group(2))
                for match in _IMAGE_ATT_RE.finditer(msg.content)
            ]
            if not candidates:
                return -1, []
            images = await asyncio.to_thread(
                _load_image_candidates, candidates[:4]
            )
            return (idx, images) if images else (-1, [])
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
        if self._protocol == "openai-responses":
            headers["Authorization"] = f"Bearer {self._api_key}"
            params = _normalize_responses_params(self.default_parameters)
            body = {
                **params,
                "model": self._model_id,
                "input": _responses_vision_input(request, idx, images),
                "stream": True,
            }
            if request.tools:
                body["tools"] = _responses_tools(request)
            endpoint = (
                self._base_url
                if self._base_url.endswith("/responses")
                else f"{self._base_url}/responses"
            )
            return endpoint, body, headers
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
        if self._http is not None:
            return await self._http.post(url, json=body, headers=headers)
        owner = getattr(self._inner, "_clients", None)
        if owner is not None:
            client = await owner.client()
            return await client.post(url, json=body, headers=headers)
        async with httpx.AsyncClient(timeout=120.0) as client:
            return await client.post(url, json=body, headers=headers)

    async def _stream_responses_vision(
        self,
        url: str,
        body: dict[str, Any],
        headers: dict[str, str],
        *,
        request: CandidateRequest,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        client: httpx.AsyncClient
        owned = False
        if self._http is not None:
            client = self._http
        else:
            owner = getattr(self._inner, "_clients", None)
            if owner is not None:
                client = await owner.client()
            else:
                client = httpx.AsyncClient(timeout=120.0)
                owned = True
        try:
            if isinstance(self._inner, ChatGPTResponsesProvider):
                return await self._inner.send_with_refresh(
                    client,
                    url,
                    body,
                    request,
                    cancel=cancel,
                    emit=emit,
                )
            def _json_fallback(raw: Any) -> ModelResponse:
                parsed = _parse_responses_vision(raw)
                if emit is not None and parsed.content:
                    emit({"channel": "content", "delta": parsed.content})
                return parsed

            return await stream_responses_body(
                client,
                url,
                body,
                headers,
                cancel=cancel,
                emit=emit,
                json_fallback=_json_fallback,
            )
        finally:
            if owned:
                await client.aclose()

    async def _run(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        if cancel.is_set():
            return ModelResponse(
                content="", finish_reason=FinishReason.CANCELLED
            )
        # Pair dangling tool_calls first: synthesized tool messages shift
        # message indices, so image lookup must run on the paired request.
        prepared = _with_paired_tool_responses(
            request, purpose="vision request"
        )
        idx, images = (
            await self._extract_images(prepared) if self._vision else (-1, [])
        )
        if cancel.is_set():
            return ModelResponse(
                content="", finish_reason=FinishReason.CANCELLED
            )
        if idx < 0 or not self._base_url or not self._model_id:
            return await self._delegate(
                prepared, attempt=attempt, cancel=cancel, emit=emit
            )
        url, body, headers = self._payload(prepared, idx, images)
        if self._protocol == "openai-responses":
            return await self._stream_responses_vision(
                url,
                body,
                headers,
                request=prepared,
                cancel=cancel,
                emit=emit,
            )
        resp = await self._post_vision(url, body, headers)
        if resp.status_code >= 400:
            code = resp.status_code
            detail = str(getattr(resp, "text", "") or "")[:2048]
            raise ProviderError(
                f"Vision HTTP {code}: {detail}",
                retryable=code in (408, 409, 429) or code >= 500,
                code=str(code),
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


@dataclass(frozen=True)
class LiveProviderSettings:
    """Validated endpoint/key settings for live OpenAI-compatible eval runs."""

    base_url: str
    api_key: str = field(repr=False)
    model_id: str = DEFAULT_EVAL_MODEL
    ca_bundle: str = ""

    def __post_init__(self) -> None:
        if not self.base_url.strip() or not self.api_key.strip():
            raise ValueError("base_url and api_key must be non-empty")


def load_provider_settings(
    env: Mapping[str, str], local_file: Path
) -> LiveProviderSettings:
    """Load provider config from NIKA_EVAL_* env vars or fallback JSON file."""
    env_url = env.get("NIKA_EVAL_BASE_URL", "").strip()
    env_key = env.get("NIKA_EVAL_API_KEY", "").strip()
    if bool(env_url) != bool(env_key):
        raise ValueError(
            "partial NIKA_EVAL_* config: set both BASE_URL and API_KEY"
        )
    if env_url and env_key:
        return LiveProviderSettings(
            base_url=env_url,
            api_key=env_key,
            model_id=env.get("NIKA_EVAL_MODEL", DEFAULT_EVAL_MODEL).strip()
            or DEFAULT_EVAL_MODEL,
            ca_bundle=env.get("SSL_CERT_FILE", "").strip(),
        )
    if not local_file.is_file():
        raise RuntimeError(
            f"Missing eval config at {local_file} and NIKA_EVAL_* env vars"
        )
    raw = json.loads(local_file.read_text(encoding="utf-8"))
    return LiveProviderSettings(
        base_url=str(raw["base_url"]),
        api_key=str(raw["api_key"]),
        model_id=str(raw.get("model_id", DEFAULT_EVAL_MODEL)),
        ca_bundle=str(raw.get("ca_bundle", "")),
    )


def build_http_client(settings: LiveProviderSettings) -> httpx.AsyncClient:
    """Build httpx AsyncClient honoring optional custom CA bundle."""
    if settings.ca_bundle.strip():
        bundle = Path(settings.ca_bundle)
        if not bundle.is_file():
            raise FileNotFoundError(f"ca_bundle not found: {bundle}")
        ctx = ssl.create_default_context(cafile=str(bundle))
        return httpx.AsyncClient(verify=ctx, timeout=DEFAULT_EVAL_TIMEOUT)
    return httpx.AsyncClient(timeout=DEFAULT_EVAL_TIMEOUT)


def build_openai_provider(
    settings: LiveProviderSettings, client: httpx.AsyncClient
) -> OpenAIProvider:
    """Build nextloop OpenAIProvider configured for live eval/daemon turns."""
    return OpenAIProvider(
        model_id=settings.model_id,
        base_url=settings.base_url,
        api_key=settings.api_key,
        default_parameters={
            "max_tokens": DEFAULT_EVAL_MAX_TOKENS,
            "temperature": 1,
        },
        timeout_seconds=DEFAULT_EVAL_TIMEOUT,
        http_client=client,
    )
