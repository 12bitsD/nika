"""Tiered providers, bounded calls, workers, and context folding for `/wish`."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, TypeVar

import nextloop as nl

from .models import RoutingModelProvider, overlay_backend_params
from .wish_gates import (
    GateCache,
    TestFallback,
    WishToolScope,
    build_wish_tool_registry,
)
from .wish_prompts import WishDomain, WishRequest

ReasoningTier = Literal["off", "low", "default"]
ProgressEmitter = Callable[[str], Awaitable[None]]
_T = TypeVar("_T")
_TIER_PARAMS = MappingProxyType({
    "off": MappingProxyType(
        {"temperature": 0.6, "thinking": {"type": "disabled"}}
    ),
    "low": MappingProxyType({"temperature": 1, "reasoning_effort": "low"}),
})
_GATE_TOOLS = frozenset({"verify_gate", "bash"})
_FOLDED_STUB = "[superseded gate/bash output folded — see latest check below]"
_COMPACT = "保留精确文件路径、行号、缺陷/优化项与最新 verify_gate 结论。"


@dataclass(frozen=True)
class WishWorkflowConfig:
    """Configuration for one `/wish` Mode workflow execution."""

    workspace_root: Path | None = None
    doc_craft_prompt: str = ""
    doc_research_prompt: str = ""
    read_only: bool = False
    base_env: Mapping[str, str] | None = None
    max_shards: int = 4
    verifier_steps: int = 8
    coder_steps: int = 16
    polish_steps: int = 10
    call_timeout_s: float = 120.0
    worker_timeout_s: float = 300.0


@dataclass(frozen=True)
class WishOutcome:
    """Final user-facing report and telemetry produced by `/wish` Mode."""

    final_text: str
    domain: WishDomain
    calls: int
    input_tokens: int
    output_tokens: int
    wall_seconds: float
    gate_passed: bool
    stage_metrics: dict[str, dict[str, Any]]


@dataclass
class WishMeter:
    """Cumulative LLM call and token telemetry for one `/wish` execution."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stage_metrics: dict[str, dict[str, Any]] = field(default_factory=dict)

    def record(self, resp: nl.ModelResponse) -> None:
        self.calls += 1
        if resp.usage is not None:
            self.input_tokens += resp.usage.input_tokens or 0
            self.output_tokens += resp.usage.output_tokens or 0

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        if not name:
            yield
            return
        s0 = (
            time.monotonic(), self.calls, self.input_tokens, self.output_tokens
        )
        try:
            yield
        finally:
            self.stage_metrics[name] = {
                "wall_s": round(time.monotonic() - s0[0], 2),
                "calls": self.calls - s0[1],
                "in_tok": self.input_tokens - s0[2],
                "out_tok": self.output_tokens - s0[3],
            }

    def outcome(
        self, req: WishRequest, *, text: str, ok: bool, t0: float
    ) -> WishOutcome:
        wall = round(time.monotonic() - t0, 2)
        tok_k = round((self.input_tokens + self.output_tokens) / 1e3, 1)
        foot = (
            f"\n\n---\n_✨ `/wish` (`{req.domain}`) · "
            f"{self.calls} calls · {tok_k}k tok · {wall}s_"
        )
        return WishOutcome(
            text + foot, req.domain, self.calls, self.input_tokens,
            self.output_tokens, wall, ok, self.stage_metrics,
        )


def tier_provider(
    provider: nl.ModelProvider, tier: ReasoningTier
) -> tuple[nl.ModelProvider, bool]:
    """Return `(tiered_provider, owns_overlay)` for a reasoning budget tier."""
    params = _TIER_PARAMS.get(tier)
    if not params:
        return provider, False
    if isinstance(provider, RoutingModelProvider):
        return provider.with_parameters(params), True
    if isinstance(provider, nl.OpenAIProvider):
        ov = overlay_backend_params(provider, params)
        owns = isinstance(ov, nl.OpenAIProvider) and ov.http_client is None
        return ov, owns
    return provider, False


async def close_tiered_provider(
    provider: nl.ModelProvider, *, owns_overlay: bool
) -> None:
    """Close ephemeral overlay clients without touching shared base clients."""
    if not owns_overlay:
        return
    if isinstance(provider, RoutingModelProvider):
        await provider.close_overlays()
    elif isinstance(provider, nl.OpenAIProvider):
        await provider.close()


def fold_superseded_gate_messages(
    messages: Sequence[nl.Message],
) -> tuple[nl.Message, ...]:
    """Fold older `verify_gate`/`bash` tool outputs, keeping only the latest."""
    if len(messages) <= 2:
        return messages if isinstance(messages, tuple) else tuple(messages)
    ids = {
        c.call_id for m in messages for c in m.tool_calls
        if c.name in _GATE_TOOLS
    }
    idxs = [
        i for i, m in enumerate(messages)
        if m.role == "tool" and m.tool_call_id in ids
    ]
    if len(idxs) <= 1:
        return messages if isinstance(messages, tuple) else tuple(messages)
    stale = set(idxs[:-1])
    return tuple(
        nl.Message("tool", _FOLDED_STUB, tool_call_id=m.tool_call_id)
        if i in stale else m
        for i, m in enumerate(messages)
    )


class SlidingGateContextProvider:
    """Provider wrapper: gate folding, fast cancel, timeout->retryable, meter."""

    def __init__(
        self, inner: nl.ModelProvider, meter: WishMeter,
        *, timeout_s: float = 120.0,
    ) -> None:
        self._inner, self._meter, self._timeout_s = inner, meter, timeout_s

    async def complete(
        self, request: nl.CandidateRequest, *,
        attempt: int, cancel: asyncio.Event,
    ) -> nl.ModelResponse:
        if cancel.is_set():
            raise asyncio.CancelledError
        msgs = fold_superseded_gate_messages(request.messages)
        req = (
            request if msgs is request.messages
            else replace(request, messages=msgs)
        )
        coro = self._inner.complete(req, attempt=attempt, cancel=cancel)
        try:
            resp = await asyncio.wait_for(coro, timeout=self._timeout_s)
        except TimeoutError as exc:
            if cancel.is_set():
                raise asyncio.CancelledError from exc
            msg = f"call timed out after {self._timeout_s:g}s"
            raise nl.ProviderError(msg, retryable=True) from exc
        if cancel.is_set() or resp.finish_reason == nl.FinishReason.CANCELLED:
            raise asyncio.CancelledError
        self._meter.record(resp)
        return resp


class _Sink:
    def __init__(self) -> None:
        self.parts: list[str] = []

    async def deliver(self, message: nl.FinalMessage) -> None:
        if message.content:
            self.parts.append(message.content)


async def _retry_shot(
    prov: SlidingGateContextProvider, req: nl.CandidateRequest,
    cancel: asyncio.Event,
) -> nl.ModelResponse:
    for i in range(3):
        try:
            return await prov.complete(req, attempt=i + 1, cancel=cancel)
        except nl.ProviderError as exc:
            if cancel.is_set():
                raise asyncio.CancelledError from exc
            if not exc.retryable or i >= 2:
                raise
            with suppress(TimeoutError):
                await asyncio.wait_for(cancel.wait(), timeout=1.5 * (i + 1))
    raise RuntimeError("unreachable retry exit")


async def _run_bounded_loop(
    turn: nl.TurnContext, cancel: asyncio.Event, timeout_s: float
) -> None:
    loop = nl.AgentLoop()
    tasks = (
        asyncio.create_task(loop.run(turn)),
        asyncio.create_task(cancel.wait()),
    )
    try:
        done, _ = await asyncio.wait(
            tasks, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
        )
        if tasks[0] in done:
            out = tasks[0].result()
            if out.status == nl.TurnStatus.CANCELLED or cancel.is_set():
                raise asyncio.CancelledError
            if out.status == nl.TurnStatus.FAILED:
                raise RuntimeError(out.error or "wish worker failed")
            return
        await loop.cancel(turn.session_id, "wish_stop")
        if cancel.is_set():
            raise asyncio.CancelledError
        raise TimeoutError(f"worker timed out after {timeout_s:g}s")
    finally:
        if not tasks[0].done():
            with suppress(BaseException):
                await asyncio.shield(loop.cancel(turn.session_id, "wish_stop"))
        for t in tasks:
            t.cancel()
        with suppress(BaseException):
            await asyncio.gather(*tasks, return_exceptions=True)


def _unwrap_shard(item: str | BaseException, cancel: asyncio.Event) -> str:
    if isinstance(item, BaseException):
        if not isinstance(item, Exception) or cancel.is_set():
            raise item
        return f"[SHARD_ERROR] {type(item).__name__}: {item}"
    return item


@dataclass(frozen=True)
class WishRunCtx:
    """Shared execution context with metered shot, fanout, and worker ops."""

    cfg: WishWorkflowConfig
    fast_p: nl.ModelProvider
    low_p: nl.ModelProvider
    meter: WishMeter
    session_id: str
    cancel: asyncio.Event
    emit: ProgressEmitter
    gate_cache: GateCache = field(default_factory=dict)
    _worker_caches: dict[str, GateCache] = field(
        default_factory=dict, init=False, repr=False
    )

    def _wrapped(self, tier: ReasoningTier) -> SlidingGateContextProvider:
        inner = self.low_p if tier == "low" else self.fast_p
        return SlidingGateContextProvider(
            inner, self.meter, timeout_s=self.cfg.call_timeout_s
        )

    async def say(self, line: str) -> None:
        with suppress(Exception):
            await self.emit(line)

    async def step(self, line: str, work: Awaitable[_T]) -> _T:
        _, result = await asyncio.gather(self.say(line), work)
        return result

    def scope(
        self, tag: str, *, paths: frozenset[Path] | None = None,
        fb: TestFallback = "all",
    ) -> WishToolScope:
        cache = (
            self._worker_caches.setdefault(tag, {})
            if paths is not None
            else None
        )
        if self.cfg.read_only:
            return WishToolScope(
                allow_write=False, allow_bash=False,
                allowed_write_paths=None, worker_tag=tag,
                base_env=self.cfg.base_env, gate_cache=None,
                test_fallback="skip", cancel=self.cancel,
            )
        return WishToolScope(
            allow_write=paths is not None, allow_bash=paths is None,
            allowed_write_paths=paths, worker_tag=tag,
            base_env=self.cfg.base_env, gate_cache=cache,
            test_fallback=fb, cancel=self.cancel,
        )

    async def shot(
        self, tag: str, *, sp: str, up: str,
        tier: ReasoningTier = "off", stage: str = "",
    ) -> str:
        if self.cancel.is_set():
            raise asyncio.CancelledError
        msgs = (nl.Message("system", sp), nl.Message("user", up))
        req = nl.CandidateRequest(f"{self.session_id}:{tag}", 1, 1, msgs, ())
        with self.meter.stage(stage):
            resp = await _retry_shot(self._wrapped(tier), req, self.cancel)
            if (
                self.cancel.is_set()
                or resp.finish_reason == nl.FinishReason.CANCELLED
            ):
                raise asyncio.CancelledError
            return (resp.content or "").strip()

    async def fanout(
        self, stage: str, coros: Sequence[Awaitable[str]]
    ) -> list[str]:
        if self.cancel.is_set():
            raise asyncio.CancelledError
        with self.meter.stage(stage):
            raw = await asyncio.gather(*coros, return_exceptions=True)
            if self.cancel.is_set():
                raise asyncio.CancelledError
            return [_unwrap_shard(x, self.cancel) for x in raw]

    async def worker(
        self, root: Path, tag: str, *, sp: str, prompt: str,
        scope: WishToolScope, max_steps: int,
    ) -> str:
        if self.cancel.is_set():
            raise asyncio.CancelledError
        sink = _Sink()
        cfg = nl.LoopConfig(
            system_prompt=sp, compaction_prompt=_COMPACT,
            context_window=256_000, output_reserve=8_192, max_steps=max_steps,
        )
        turn = nl.TurnContext(
            session_id=f"{self.session_id}:{tag}", initial_input=prompt,
            config=cfg, store=nl.InMemoryEventStore(),
            provider=self._wrapped("low"),
            tools=build_wish_tool_registry(root, scope), delivery=sink,
        )
        await _run_bounded_loop(turn, self.cancel, self.cfg.worker_timeout_s)
        return "\n\n".join(sink.parts).strip()
