"""Provider, reasoning-tier, and sliding-context harness for `/wish` Mode.

Spec / Ownership:
- Adaptive Reasoning-Tiering (`off` / `low` / `default`) without mutating
  nextloop core or normal-turn provider behavior.
- Pure 1-shot `CandidateRequest(tools=())` bypass with usage metering.
- `SlidingGateContextProvider` folding superseded `verify_gate`/`bash` logs.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from nextloop import (
    CandidateRequest,
    Message,
    ModelProvider,
    ModelResponse,
    OpenAIProvider,
    ProviderError,
)

from .models import RoutingModelProvider

ReasoningTier = Literal["off", "low", "default"]

_TIER_PARAMS: dict[ReasoningTier, dict[str, Any]] = {
    "off": {"temperature": 0.6, "thinking": {"type": "disabled"}},
    "low": {"temperature": 1, "reasoning_effort": "low"},
    "default": {},
}
_GATE_TOOLS = frozenset({"verify_gate", "bash"})
_FOLDED_STUB = "[superseded gate/bash output folded — see latest check below]"


@dataclass(frozen=True)
class OneShotCall:
    """Parameters for a zero-tool 1-shot LLM call."""

    session_id: str
    system_prompt: str
    user_prompt: str
    max_retries: int = 3


@dataclass
class WishMeter:
    """Cumulative LLM call and token telemetry for one `/wish` execution."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stage_metrics: dict[str, dict[str, Any]] = field(default_factory=dict)

    def record(self, response: ModelResponse) -> None:
        self.calls += 1
        usage = response.usage
        if usage is None:
            return
        self.input_tokens += usage.input_tokens or 0
        self.output_tokens += usage.output_tokens or 0

    def snapshot(self) -> tuple[float, int, int, int]:
        return (
            time.monotonic(),
            self.calls,
            self.input_tokens,
            self.output_tokens,
        )

    def finish_stage(
        self, name: str, snap: tuple[float, int, int, int]
    ) -> None:
        t0, c0, i0, o0 = snap
        self.stage_metrics[name] = {
            "wall_s": round(time.monotonic() - t0, 1),
            "calls": self.calls - c0,
            "in_tok": self.input_tokens - i0,
            "out_tok": self.output_tokens - o0,
        }


def tier_provider(
    provider: ModelProvider, tier: ReasoningTier
) -> tuple[ModelProvider, bool]:
    """Return `(tiered_provider, owns_overlay)` for a reasoning budget tier."""
    params = _TIER_PARAMS[tier]
    if not params:
        return provider, False
    if isinstance(provider, RoutingModelProvider):
        return provider.with_parameters(params), True
    if isinstance(provider, OpenAIProvider):
        merged = {**provider.default_parameters, **params}
        clone = OpenAIProvider(
            model_id=provider.model_id,
            base_url=provider.base_url,
            api_key=provider.api_key,
            default_parameters=merged,
            timeout_seconds=provider.timeout_seconds,
            http_client=provider.http_client,
        )
        return clone, provider.http_client is None
    return provider, False


async def close_tiered_provider(
    provider: ModelProvider, *, owns_overlay: bool
) -> None:
    """Close ephemeral overlay resources without touching shared base clients."""
    if not owns_overlay:
        return
    if isinstance(provider, RoutingModelProvider):
        await provider.close_overlays()
    elif isinstance(provider, OpenAIProvider):
        await provider.close()


def _gate_call_ids(messages: Sequence[Message]) -> set[str]:
    return {
        call.call_id
        for msg in messages
        for call in msg.tool_calls
        if call.name in _GATE_TOOLS
    }


def fold_superseded_gate_messages(
    messages: Sequence[Message],
) -> tuple[Message, ...]:
    """Fold older `verify_gate`/`bash` tool outputs, keeping only the latest."""
    gate_ids = _gate_call_ids(messages)
    gate_indices = [
        idx
        for idx, msg in enumerate(messages)
        if msg.role == "tool" and msg.tool_call_id in gate_ids
    ]
    if len(gate_indices) <= 1:
        return tuple(messages)
    stale = set(gate_indices[:-1])
    return tuple(
        Message(
            role="tool",
            content=_FOLDED_STUB,
            tool_call_id=msg.tool_call_id,
        )
        if idx in stale
        else msg
        for idx, msg in enumerate(messages)
    )


class SlidingGateContextProvider:
    """ModelProvider wrapper folding stale gate outputs and metering usage."""

    def __init__(self, inner: ModelProvider, meter: WishMeter) -> None:
        self._inner = inner
        self._meter = meter

    def _folded(self, request: CandidateRequest) -> CandidateRequest:
        msgs = fold_superseded_gate_messages(request.messages)
        if msgs == request.messages:
            return request
        return CandidateRequest(
            session_id=request.session_id,
            turn=request.turn,
            step=request.step,
            messages=msgs,
            tools=request.tools,
        )

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        resp = await self._inner.complete(
            self._folded(request), attempt=attempt, cancel=cancel
        )
        self._meter.record(resp)
        return resp

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None],
    ) -> ModelResponse:
        folded = self._folded(request)
        if hasattr(self._inner, "complete_with_preview"):
            preview_fn = self._inner.complete_with_preview
            resp: ModelResponse = await preview_fn(
                folded, attempt=attempt, cancel=cancel, emit=emit
            )
        else:
            resp = await self._inner.complete(
                folded, attempt=attempt, cancel=cancel
            )
        self._meter.record(resp)
        return resp


async def one_shot_complete(
    provider: ModelProvider,
    call: OneShotCall,
    *,
    cancel: asyncio.Event,
    meter: WishMeter,
) -> str:
    """Execute a pure 0-tool LLM call with bounded retry and metering."""
    req = CandidateRequest(
        session_id=call.session_id,
        turn=1,
        step=1,
        messages=(
            Message(role="system", content=call.system_prompt),
            Message(role="user", content=call.user_prompt),
        ),
        tools=(),
    )
    for retry in range(call.max_retries):
        if cancel.is_set():
            raise asyncio.CancelledError
        try:
            resp = await provider.complete(
                req, attempt=retry + 1, cancel=cancel
            )
            meter.record(resp)
            return (resp.content or "").strip()
        except ProviderError as exc:
            if not exc.retryable or retry + 1 >= call.max_retries:
                raise
            await asyncio.sleep(min(10.0, 2.0 * (retry + 1)))
    return ""
