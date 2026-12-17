"""Read-only session context watermarks, cumulative usage, and TTFT probes.

Spec / Ownership:
- Watermark numerator anchors on the latest real inference `input_tokens`
  within the current EPOCH and advances by incremental surface UTF-8 bytes
  (`ΔB // 4`). Before the first inference of an EPOCH it falls back to
  `(base_overhead_bytes + surface_bytes + 3) // 4`.
- Cumulative tokens / steps / turns / compactions fold `load_recovery`
  once on cold load (off the event loop) and update in O(1) on step events.
- Never touches SQLite on the `text_delta` hot path.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from typing import Any

from nextloop import Event, EventStore, EventType, ModelUsage, SurfaceOp
from nextloop.adapters.capabilities import read_last_seq
from nextloop.events.project import compaction_message

DEFAULT_METER_WINDOW = 128_000
DEFAULT_METER_RESERVE = 4_096
DEFAULT_OVERHEAD_BYTES = 12_000
_TTFT_TURN_RETENTION = 16

_SURFACE_MESSAGE_TYPES = frozenset(
    {
        EventType.USER_MESSAGE,
        EventType.ASSISTANT_MESSAGE,
        EventType.TOOL_RESULT,
        EventType.RECONCILIATION_RESULT,
    }
)


def _nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return max(0, int(value))


def _valid_window(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return DEFAULT_METER_WINDOW
    return int(value)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def cache_hit_rate(
    input_tokens: Any,
    cached_tokens: Any,
    *,
    includes_cached: bool = True,
) -> float | None:
    """Clamp cached/input ratio to [0, 1]; None when unavailable.

    OpenAI prompt_tokens include cached tokens (includes_cached=True), while
    Anthropic input_tokens exclude cache read/creation tokens.
    """
    inp = _finite_number(input_tokens)
    cached = _finite_number(cached_tokens)
    if inp is None or inp < 0 or cached is None:
        return None
    denom = inp if includes_cached else inp + max(0.0, cached)
    if denom <= 0:
        return None
    return round(min(1.0, max(0.0, cached / denom)), 3)


def message_wire_bytes(data: Mapping[str, Any]) -> int:
    """Estimate canonical JSON wire bytes of one stored surface message."""
    size = 96 + len(str(data.get("content") or "").encode("utf-8"))
    calls = data.get("tool_calls")
    if isinstance(calls, Sequence) and not isinstance(calls, (str, bytes)):
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            size += 72
            size += len(str(call.get("name") or "").encode("utf-8"))
            size += len(str(call.get("arguments") or "").encode("utf-8"))
            size += len(str(call.get("call_id") or "").encode("utf-8"))
    return size


class SessionContextMeter:
    """Thread-safe per-session watermark, cumulative counters, and TTFT."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._context_window = DEFAULT_METER_WINDOW
        self._output_reserve = DEFAULT_METER_RESERVE
        self._base_overhead_bytes = DEFAULT_OVERHEAD_BYTES
        self._turn_t0: dict[int, float] = {}
        self._step_t0: dict[tuple[int, int], float] = {}
        self._turn_ttft: dict[int, float] = {}
        self._step_ttft: dict[tuple[int, int], float] = {}
        self._invoke_bytes: dict[tuple[int, int], int] = {}
        self._folded_attempts: set[tuple[int, int, int]] = set()
        self._latest_compaction_coord: tuple[int, int] = (0, 0)
        self._reset_fold()

    def _reset_fold(self) -> None:
        self.loaded = False
        self.last_seq = 0
        self.total_input = 0
        self.total_output = 0
        self.total_cached = 0
        self.has_cache_data = False
        self._uncached_addon = 0
        self._last_call_includes_cached = True
        self.steps = 0
        self.turns = 0
        self.max_turn_started = 0
        self.max_step_in_turn: dict[int, int] = {}
        self.compactions = 0
        self.epoch_seq = 0
        self.last_compaction_seq = 0
        self.last_attempt_seq = 0
        self.surface_bytes = 0
        self.has_messages = False
        self.anchor_input: int | None = None
        self.anchor_bytes = 0
        self.last_call_input: int | None = None
        self.last_call_output = 0
        self.last_call_cached: int | None = None
        self.last_model: str | None = None

    def set_config(
        self,
        *,
        context_window: int,
        output_reserve: int,
        base_overhead_bytes: int | None = None,
    ) -> None:
        window = _valid_window(context_window)
        reserve = min(_nonneg_int(output_reserve), max(0, window // 4))
        with self._lock:
            self._context_window = window
            self._output_reserve = reserve
            if base_overhead_bytes is not None:
                self._base_overhead_bytes = _nonneg_int(base_overhead_bytes)

    def _consume_totals(
        self, inp: int, out: int, cached_raw: Any
    ) -> int | None:
        self.total_input += inp
        self.total_output += out
        cached_num = _finite_number(cached_raw)
        if cached_num is None:
            return None
        cached = max(0, int(cached_num))
        self.has_cache_data = True
        self.total_cached += cached
        return cached

    def _consume_attempt(self, event: Event) -> None:
        payload = event.payload
        model = payload.get("model")
        if isinstance(model, str) and model:
            self.last_model = model
        usage = payload.get("usage")
        if not isinstance(usage, Mapping):
            return
        inp = _nonneg_int(usage.get("input_tokens"))
        out = _nonneg_int(usage.get("output_tokens"))
        if payload.get("status") != "success" and inp == 0 and out == 0:
            return
        cached = self._consume_totals(
            inp, out, usage.get("cached_input_tokens")
        )
        if isinstance(usage, Mapping):
            raw_inc = usage.get("input_includes_cached")
        else:
            raw_inc = getattr(usage, "input_includes_cached", None)
        if raw_inc is None:
            raw_inc = payload.get("input_includes_cached", True)
        includes_cached = raw_inc is not False
        if not includes_cached and cached:
            self._uncached_addon += cached
        self._folded_attempts.add((event.turn, event.step, event.attempt))
        if (
            payload.get("status") != "success"
            or payload.get("purpose") != "inference"
            or event.seq < self.epoch_seq
        ):
            return
        self.anchor_input = inp
        self.anchor_bytes = self.surface_bytes
        self.last_call_input = inp
        self.last_call_output = out
        self.last_call_cached = cached
        self._last_call_includes_cached = includes_cached
        self.last_attempt_seq = event.seq

    def _consume_compaction(self, event: Event) -> None:
        is_clear = event.payload.get("trigger") == "clear"
        if not is_clear:
            if event.seq > self.last_compaction_seq:
                self.compactions += 1
                self.last_compaction_seq = event.seq
            coord = (event.turn, event.step)
            if coord >= self._latest_compaction_coord:
                self._latest_compaction_coord = coord
        self.epoch_seq = max(self.epoch_seq, event.seq)
        summary = str(event.payload.get("summary") or "")
        content = compaction_message(event.payload).content
        self.surface_bytes = 96 + len(content.encode("utf-8"))
        self.has_messages = bool(summary.strip())
        if event.seq >= self.last_attempt_seq:
            self.anchor_input = None
            self.anchor_bytes = self.surface_bytes

    def _consume_surface_message(self, event: Event) -> None:
        msg = event.payload.get("message")
        if isinstance(msg, Mapping):
            self.surface_bytes += message_wire_bytes(msg)
            self.has_messages = True

    def fold_full(self, events: Sequence[Event], *, last_seq: int) -> None:
        """Rebuild cumulative totals and current-EPOCH state in one pass."""
        with self._lock:
            if self.loaded and last_seq < self.last_seq:
                return
            self._reset_fold()
            self._folded_attempts.clear()
            for event in events:
                et = event.event_type
                if et == EventType.TURN_START:
                    self.turns += 1
                    self.max_turn_started = max(
                        self.max_turn_started, event.turn
                    )
                elif et == EventType.STEP_START:
                    self.steps += 1
                    prev = self.max_step_in_turn.get(event.turn, 0)
                    self.max_step_in_turn[event.turn] = max(prev, event.step)
                elif et == EventType.COMPACTION:
                    self._consume_compaction(event)
                elif et == EventType.ASSISTANT_ATTEMPT:
                    self._consume_attempt(event)
                elif (
                    event.surface_op == SurfaceOp.APPEND
                    and et in _SURFACE_MESSAGE_TYPES
                    and event.seq >= self.epoch_seq
                ):
                    self._consume_surface_message(event)
            cutoff = self.max_turn_started - 2
            for tkey in [t for t in self.max_step_in_turn if t < cutoff]:
                self.max_step_in_turn.pop(tkey, None)
            att_cutoff = self.max_turn_started - _TTFT_TURN_RETENTION
            for akey in [k for k in self._folded_attempts if k[0] < att_cutoff]:
                self._folded_attempts.discard(akey)
            self.last_seq = max(last_seq, events[-1].seq if events else 0)
            self.loaded = True

    def feed_surface(self, surface: Sequence[Event]) -> None:
        """Refresh current-EPOCH surface bytes from a loaded surface."""
        if not surface:
            return
        with self._lock:
            compactions = [
                e for e in surface if e.event_type == EventType.COMPACTION
            ]
            latest_comp = compactions[-1] if compactions else None
            if latest_comp is not None:
                self._consume_compaction(latest_comp)
            else:
                self.surface_bytes = 0
                self.has_messages = False
            epoch_seq = self.epoch_seq
            total_bytes = 0
            has_msg = self.has_messages
            for event in surface:
                if event.seq < epoch_seq:
                    continue
                if (
                    event.surface_op == SurfaceOp.APPEND
                    and event.event_type in _SURFACE_MESSAGE_TYPES
                ):
                    msg = event.payload.get("message")
                    if isinstance(msg, Mapping):
                        total_bytes += message_wire_bytes(msg)
                        has_msg = True
            if latest_comp is not None:
                content = compaction_message(latest_comp.payload).content
                total_bytes += 96 + len(content.encode("utf-8"))
            self.surface_bytes = total_bytes
            self.has_messages = has_msg
            self.last_seq = max(self.last_seq, surface[-1].seq)

    def record_live_step_start(self, turn: int, step: int) -> None:
        """Advance live turn/step counters past the folded high-water mark."""
        with self._lock:
            if turn > self.max_turn_started:
                self.turns += turn - self.max_turn_started
                self.max_turn_started = turn
            prev = self.max_step_in_turn.get(turn, 0)
            if step > prev:
                self.steps += step - prev
                self.max_step_in_turn[turn] = step
            cutoff = turn - 2
            for tkey in [t for t in self.max_step_in_turn if t < cutoff]:
                self.max_step_in_turn.pop(tkey, None)

    def record_live_usage(
        self,
        usage: ModelUsage,
        *,
        turn: int = 0,
        step: int = 0,
        attempt: int = 1,
        model: str | None = None,
        includes_cached: bool = True,
    ) -> None:
        """Anchor watermark and advance totals on ATTEMPT_ENDED in O(1)."""
        with self._lock:
            if (turn, step, attempt) in self._folded_attempts:
                return
            if (
                self._latest_compaction_coord != (0, 0)
                and (turn, step) <= self._latest_compaction_coord
            ):
                return
            inp = _nonneg_int(usage.input_tokens)
            out = _nonneg_int(usage.output_tokens)
            cached = self._consume_totals(
                inp, out, usage.cached_input_tokens
            )
            if not includes_cached and cached:
                self._uncached_addon += cached
            self.anchor_input = inp
            self.anchor_bytes = self._invoke_bytes.get(
                (turn, step), self.surface_bytes
            )
            self.last_call_input = inp
            self.last_call_output = out
            self.last_call_cached = cached
            self._last_call_includes_cached = includes_cached
            if model:
                self.last_model = model

    def _prune_ttft(self, turn: int) -> None:
        cutoff = turn - _TTFT_TURN_RETENTION
        if cutoff <= 0:
            return
        for key in [t for t in self._turn_t0 if t < cutoff]:
            self._turn_t0.pop(key, None)
            self._turn_ttft.pop(key, None)
        for skey in [k for k in self._step_t0 if k[0] < cutoff]:
            self._step_t0.pop(skey, None)
            self._step_ttft.pop(skey, None)
            self._invoke_bytes.pop(skey, None)

    def record_invoke_start(
        self, turn: int, step: int, *, surface_bytes: int | None = None
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._turn_t0.setdefault(turn, now)
            self._step_t0.setdefault((turn, step), now)
            if surface_bytes is not None:
                self._invoke_bytes.setdefault((turn, step), surface_bytes)
            self._prune_ttft(turn)

    def record_first_chunk(self, turn: int, step: int) -> None:
        now = time.monotonic()
        with self._lock:
            step_t0 = self._step_t0.get((turn, step))
            if step_t0 is not None and (turn, step) not in self._step_ttft:
                elapsed = round(max(0.0, (now - step_t0) * 1000), 1)
                self._step_ttft[(turn, step)] = elapsed
            turn_t0 = self._turn_t0.get(turn)
            if turn_t0 is not None and turn not in self._turn_ttft:
                elapsed_turn = round(max(0.0, (now - turn_t0) * 1000), 1)
                self._turn_ttft[turn] = elapsed_turn

    def ttft_for(
        self, turn: int, step: int
    ) -> tuple[float | None, float | None]:
        with self._lock:
            return (
                self._step_ttft.get((turn, step)),
                self._turn_ttft.get(turn),
            )

    def snapshot(
        self,
        *,
        session_id: str,
        specialist: str,
        can_compact: bool = True,
        model: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            window = max(1, self._context_window)
            if self.anchor_input is not None:
                delta = max(0, (self.surface_bytes - self.anchor_bytes) // 4)
                used = self.anchor_input + delta
                source = "usage+delta"
            elif self.has_messages:
                used = max(
                    1,
                    (self._base_overhead_bytes + self.surface_bytes + 3) // 4,
                )
                source = "estimate"
            else:
                used = 0
                source = "estimate"
            ratio = round(max(0.0, used / window), 4)
            if ratio < 0.60:
                level = "normal"
            elif ratio < 0.75:
                level = "warn"
            else:
                level = "critical"
            last_call: dict[str, Any] | None = None
            if self.last_call_input is not None:
                last_call = {
                    "input_tokens": self.last_call_input,
                    "output_tokens": self.last_call_output,
                    "cached_input_tokens": self.last_call_cached,
                    "cache_hit_rate": cache_hit_rate(
                        self.last_call_input,
                        self.last_call_cached,
                        includes_cached=self._last_call_includes_cached,
                    ),
                }
            total_rate = (
                cache_hit_rate(
                    self.total_input + self._uncached_addon,
                    self.total_cached,
                )
                if self.has_cache_data
                else None
            )
            return {
                "session_id": session_id,
                "specialist": specialist,
                "has_session": bool(session_id),
                "model": model or self.last_model,
                "used_tokens": used,
                "context_window": window,
                "output_reserve": self._output_reserve,
                "usage_ratio": ratio,
                "compaction_threshold_tokens": int(window * 0.75),
                "hard_limit_tokens": max(0, window - self._output_reserve),
                "level": level,
                "source": source,
                "last_call": last_call,
                "totals": {
                    "input_tokens": self.total_input,
                    "output_tokens": self.total_output,
                    "total_tokens": self.total_input + self.total_output,
                    "cached_input_tokens": (
                        self.total_cached if self.has_cache_data else None
                    ),
                    "cache_hit_rate": total_rate,
                    "steps": self.steps,
                    "turns": self.turns,
                    "compactions": self.compactions,
                },
                "can_compact": bool(can_compact and session_id),
                "updated_seq": self.last_seq,
            }


def empty_snapshot(
    *,
    specialist: str,
    context_window: int,
    output_reserve: int,
    model: str | None = None,
) -> dict[str, Any]:
    """Zero-state HUD payload for a specialist without a resident session."""
    meter = SessionContextMeter()
    meter.set_config(
        context_window=context_window, output_reserve=output_reserve
    )
    return meter.snapshot(
        session_id="", specialist=specialist, can_compact=False, model=model
    )


class ContextMeterRegistry:
    """Bounded LRU registry of session meters (128 resident sessions)."""

    def __init__(self, maxsize: int = 128) -> None:
        self._maxsize = max(1, maxsize)
        self._lock = threading.Lock()
        self._meters: OrderedDict[str, SessionContextMeter] = OrderedDict()

    def meter_for(self, session_id: str) -> SessionContextMeter:
        with self._lock:
            meter = self._meters.get(session_id)
            if meter is not None:
                self._meters.move_to_end(session_id)
                return meter
            meter = SessionContextMeter()
            self._meters[session_id] = meter
            while len(self._meters) > self._maxsize:
                self._meters.popitem(last=False)
            return meter

    def evict(self, session_id: str) -> None:
        with self._lock:
            self._meters.pop(session_id, None)

    def record_invoke_start(
        self,
        session_id: str,
        turn: int,
        step: int,
        *,
        surface_bytes: int | None = None,
    ) -> None:
        if session_id:
            self.meter_for(session_id).record_invoke_start(
                turn, step, surface_bytes=surface_bytes
            )

    def record_first_chunk(
        self, session_id: str, turn: int, step: int
    ) -> None:
        if session_id:
            self.meter_for(session_id).record_first_chunk(turn, step)

    def ttft_for(
        self, session_id: str, turn: int, step: int
    ) -> tuple[float | None, float | None]:
        if not session_id:
            return None, None
        return self.meter_for(session_id).ttft_for(turn, step)

    def fold_events(
        self, session_id: str, events: Sequence[Event]
    ) -> None:
        if not session_id:
            return
        last_seq = events[-1].seq if events else 0
        self.meter_for(session_id).fold_full(events, last_seq=last_seq)

    def snapshot_cached(
        self,
        session_id: str,
        *,
        specialist: str,
        can_compact: bool = True,
        model: str | None = None,
    ) -> dict[str, Any]:
        return self.meter_for(session_id).snapshot(
            session_id=session_id,
            specialist=specialist,
            can_compact=can_compact,
            model=model,
        )

    async def snapshot_for(
        self,
        store: EventStore,
        session_id: str,
        *,
        specialist: str,
        context_window: int,
        output_reserve: int,
        base_overhead_bytes: int | None = None,
        can_compact: bool = True,
        model: str | None = None,
    ) -> dict[str, Any]:
        meter = self.meter_for(session_id)
        meter.set_config(
            context_window=context_window,
            output_reserve=output_reserve,
            base_overhead_bytes=base_overhead_bytes,
        )
        last_seq = await read_last_seq(store, session_id)
        if not meter.loaded or meter.last_seq != last_seq:
            events = await store.load_recovery(session_id)
            await asyncio.to_thread(
                meter.fold_full, events, last_seq=last_seq
            )
        return meter.snapshot(
            session_id=session_id,
            specialist=specialist,
            can_compact=can_compact,
            model=model,
        )


CONTEXT_METERS = ContextMeterRegistry()
