"""Task and thread phase timelines assembled from existing persisted telemetry.

Read-only: uses ``tasks``, ``output_events``, and nextloop ``session_events``
(via ``load_turn_range`` + ``project_traces``). Performs ZERO writes on the
per-token hot path (and zero writes on query).

Wall-clock honesty:
- Within each phase, overlapping/nested/parallel intervals are merged into
  their set union before summing durations (never summed naively).
- Phases are partitioned by precedence (peer_wait > tool_exec > model_ttft >
  model_generating > queued > unobserved), so phase wall_ms values never
  double-count overlapping spans and sum to the total observed span.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from nika.contracts import TASK_TERMINAL_STATUSES, OutputEvent, TaskStatus
from nika.storage.ledger_records import (
    TaskRecord,
)

PHASE_ORDER = (
    "queued",
    "model_ttft",
    "model_generating",
    "tool_exec",
    "peer_wait",
    "unobserved",
)
_PEER_TOOL_NAMES = frozenset({"message_peer", "consult_peer", "peer_await"})
_MAX_TIMELINE_EVENTS = 4000
_MAX_TIMELINE_SEGMENTS = 200


def parse_ts_ms(value: str | None) -> float:
    """Parse an ISO-8601 timestamp into epoch milliseconds (0.0 if blank)."""
    if not value:
        return 0.0
    return datetime.fromisoformat(value).timestamp() * 1000.0


def format_ts_ms(epoch_ms: float) -> str:
    from datetime import UTC

    return datetime.fromtimestamp(epoch_ms / 1000.0, tz=UTC).isoformat()


def merge_intervals(
    intervals: Iterable[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Return the sorted disjoint union of [start, end) intervals."""
    ordered = sorted((s, e) for s, e in intervals if e > s)
    merged: list[tuple[float, float]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            prev_s, prev_e = merged[-1]
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def union_ms(intervals: Iterable[tuple[float, float]]) -> float:
    return sum(e - s for s, e in merge_intervals(intervals))


def clip_intervals(
    intervals: Iterable[tuple[float, float]], lo: float, hi: float
) -> list[tuple[float, float]]:
    return merge_intervals(
        (max(lo, s), min(hi, e))
        for s, e in intervals
        if min(hi, e) > max(lo, s)
    )


def intersect_intervals(
    left: Iterable[tuple[float, float]],
    right: Iterable[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Return the disjoint union of pairwise intersections left ∩ right."""
    return merge_intervals(
        (max(s1, s2), min(e1, e2))
        for s1, e1 in left
        for s2, e2 in right
        if min(e1, e2) > max(s1, s2)
    )


def subtract_intervals(
    base: Iterable[tuple[float, float]], cuts: Iterable[tuple[float, float]]
) -> list[tuple[float, float]]:
    """Set difference base \\ cuts, returned as sorted disjoint intervals."""
    blockers = merge_intervals(cuts)
    out: list[tuple[float, float]] = []
    for start, end in merge_intervals(base):
        cursor = start
        for cut_s, cut_e in blockers:
            if cut_e <= cursor or cut_s >= end:
                continue
            if cut_s > cursor:
                out.append((cursor, min(cut_s, end)))
            cursor = max(cursor, cut_e)
            if cursor >= end:
                break
        if cursor < end:
            out.append((cursor, end))
    return out


@dataclass(frozen=True)
class _ModelSpan:
    step: int
    attempt: int
    start: float
    end: float
    ttft_ms: float | None
    status: str
    error: str
    model: str


@dataclass(frozen=True)
class _ToolSpan:
    name: str
    call_id: str
    start: float
    end: float
    is_error: bool


def _iso(ms: float) -> str:
    return format_ts_ms(ms)


def _seg(start: float, end: float, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "start": _iso(start),
        "end": _iso(end),
        "duration_ms": round(end - start, 2),
    }
    item.update(extra)
    return item


def _phase_payload(
    intervals: Sequence[tuple[float, float]], **extra: Any
) -> dict[str, Any]:
    merged = merge_intervals(intervals)
    wall = sum(e - s for s, e in merged)
    shown = merged[-_MAX_TIMELINE_SEGMENTS:]
    payload: dict[str, Any] = {
        "wall_ms": round(wall, 2),
        "segment_count": len(merged),
        "segments": [_seg(s, e) for s, e in shown],
    }
    payload.update(extra)
    return payload


def _model_span_from_trace(tr: Any) -> _ModelSpan:
    return _ModelSpan(
        step=int(tr.step),
        attempt=int(tr.attempt),
        start=parse_ts_ms(tr.started_at),
        end=parse_ts_ms(tr.ended_at),
        ttft_ms=float(tr.ttft_ms) if tr.ttft_ms is not None else None,
        status=str(tr.status),
        error=str(tr.error or ""),
        model=str(tr.model or ""),
    )


def _tool_span_from_trace(tr: Any) -> _ToolSpan:
    return _ToolSpan(
        name=str(tr.name or ""),
        call_id=str(tr.call_id or ""),
        start=parse_ts_ms(tr.started_at),
        end=parse_ts_ms(tr.ended_at),
        is_error=bool(tr.is_error),
    )


def _extract_spans(
    traces: Sequence[Any],
) -> tuple[list[_ModelSpan], list[_ToolSpan], list[tuple[float, float, str]]]:
    from nextloop import ModelCallTrace, ToolCallTrace, TurnTrace

    models: list[_ModelSpan] = []
    tools: list[_ToolSpan] = []
    turns: list[tuple[float, float, str]] = []
    for tr in traces:
        if isinstance(tr, TurnTrace):
            turns.append(
                (
                    parse_ts_ms(tr.started_at),
                    parse_ts_ms(tr.ended_at),
                    tr.status,
                )
            )
        elif isinstance(tr, ModelCallTrace) and tr.purpose == "inference":
            models.append(_model_span_from_trace(tr))
        elif isinstance(tr, ToolCallTrace):
            tools.append(_tool_span_from_trace(tr))
    return models, tools, turns


def _step_matches(ev_step: Any, step: int) -> bool:
    return ev_step is None or int(ev_step) == step


def _first_token_ms(
    model: _ModelSpan, output_events: Sequence[OutputEvent]
) -> float | None:
    if model.ttft_ms is not None and model.ttft_ms > 0:
        return min(model.end, model.start + model.ttft_ms)
    for ev in output_events:
        if ev.kind == "text_delta" and _step_matches(
            ev.payload.get("step"), model.step
        ):
            ts = parse_ts_ms(ev.created_at)
            if model.start <= ts <= model.end:
                return ts
    return None


def _child_active_span(
    child: TaskRecord, parent_span_end: float
) -> tuple[float, float]:
    start = parse_ts_ms(child.created_at)
    end = (
        parse_ts_ms(child.updated_at)
        if child.status in TASK_TERMINAL_STATUSES
        else parent_span_end
    )
    return (start, max(start, end))


def _termination(task: TaskRecord) -> str:
    if task.stop_reason == "parent_cancel":
        return "parent_cancelled"
    if task.stop_reason == "approval_reject":
        return "approval_rejected"
    if task.stop_reason:
        return "user_stopped"
    if task.status == TaskStatus.INTERRUPTED:
        return "process_interrupted"
    if task.status == TaskStatus.FAILED:
        return "failed"
    if task.status in TASK_TERMINAL_STATUSES:
        return "completed"
    if task.status == TaskStatus.NEED_DECISION:
        return "waiting_approval"
    if task.status == TaskStatus.QUEUED:
        return "queued"
    return "in_progress"


def _retry_pairs(models: Sequence[_ModelSpan]) -> list[tuple[float, float]]:
    by_step: dict[int, list[_ModelSpan]] = {}
    for m in models:
        by_step.setdefault(m.step, []).append(m)
    pairs: list[tuple[float, float]] = []
    for attempts in by_step.values():
        ordered = sorted(attempts, key=lambda m: m.attempt)
        for prev, nxt in zip(ordered, ordered[1:], strict=False):
            pairs.append((prev.end, nxt.start))
    return pairs


def _gap_reason(
    start: float,
    end: float,
    retry_pairs: Sequence[tuple[float, float]],
    approval_spans: Sequence[tuple[float, float]],
    termination: str,
) -> str:
    if any(abs(start - prev_end) < 2.0 for prev_end, _nxt in retry_pairs):
        return "retry_backoff"
    if any(s < end and start < e for s, e in approval_spans if e > s):
        return "approval_wait"
    if termination in ("process_interrupted", "waiting_approval"):
        return "restart_or_uninstrumented"
    return "driver_or_scheduling"


def _partition_phases(
    raw: Mapping[str, Sequence[tuple[float, float]]],
    span: tuple[float, float],
) -> dict[str, list[tuple[float, float]]]:
    precedence = (
        "peer_wait",
        "tool_exec",
        "model_ttft",
        "model_generating",
        "queued",
    )
    claimed: list[tuple[float, float]] = []
    out: dict[str, list[tuple[float, float]]] = {}
    for name in precedence:
        clipped = clip_intervals(raw.get(name, ()), span[0], span[1])
        owned = subtract_intervals(clipped, claimed)
        out[name] = owned
        claimed.extend(owned)
    out["unobserved"] = subtract_intervals([span], claimed)
    return out


def _output_window(
    output_events: Sequence[OutputEvent], span_end: float
) -> tuple[float | None, list[tuple[float, float]]]:
    started: list[float] = []
    approvals: list[tuple[float, float]] = []
    open_at: float | None = None
    for ev in output_events:
        ts = parse_ts_ms(ev.created_at)
        if ev.kind == "task_started":
            started.append(ts)
            if open_at is not None:
                approvals.append((open_at, ts))
                open_at = None
        elif ev.kind == "need_decision" and open_at is None:
            open_at = ts
    if open_at is not None:
        approvals.append((open_at, span_end))
    return (min(started) if started else None), approvals


def _collect_retries(models: Sequence[_ModelSpan]) -> list[dict[str, Any]]:
    by_step: dict[int, list[_ModelSpan]] = {}
    for m in models:
        by_step.setdefault(m.step, []).append(m)
    retries: list[dict[str, Any]] = []
    for step in sorted(by_step):
        attempts = sorted(by_step[step], key=lambda m: m.attempt)
        for prev, nxt in zip(attempts, attempts[1:], strict=False):
            retries.append(
                {
                    "step": step,
                    "from_attempt": prev.attempt,
                    "to_attempt": nxt.attempt,
                    "error": prev.error or prev.status,
                    "backoff_ms": round(max(0.0, nxt.start - prev.end), 2),
                }
            )
    return retries


def _share(intervals: Sequence[tuple[float, float]], wall_ms: float) -> float:
    return round(union_ms(intervals) / wall_ms, 4) if wall_ms > 0 else 0.0


def _split_model_intervals(
    models: Sequence[_ModelSpan], output_events: Sequence[OutputEvent]
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], int]:
    ttft_ivs: list[tuple[float, float]] = []
    gen_ivs: list[tuple[float, float]] = []
    observed = 0
    for m in models:
        first = _first_token_ms(m, output_events)
        split_at = m.start
        if first is not None and first > m.start:
            ttft_ivs.append((m.start, first))
            observed += 1
            split_at = first
        if m.end > m.start:
            gen_ivs.append((split_at, m.end))
    return ttft_ivs, gen_ivs, observed


def _collect_phase_intervals(
    models: Sequence[_ModelSpan],
    tools: Sequence[_ToolSpan],
    children: Sequence[TaskRecord],
    output_events: Sequence[OutputEvent],
    span_start: float,
    span_end: float,
    run_start: float,
) -> tuple[dict[str, list[tuple[float, float]]], int]:
    ttft_ivs, gen_ivs, observed = _split_model_intervals(models, output_events)
    tool_ivs: list[tuple[float, float]] = []
    peer_ivs: list[tuple[float, float]] = []
    for tool in tools:
        bucket = peer_ivs if tool.name in _PEER_TOOL_NAMES else tool_ivs
        bucket.append((tool.start, tool.end))
    busy = merge_intervals([*ttft_ivs, *gen_ivs, *tool_ivs, *peer_ivs])
    idle = subtract_intervals([(span_start, span_end)], busy)
    awaited = [
        _child_active_span(c, span_end) for c in children if c.async_wait
    ]
    if awaited:
        parent_idle_waiting = clip_intervals(idle, span_start, span_end)
        peer_ivs.extend(
            iv
            for a in awaited
            for iv in intersect_intervals([a], parent_idle_waiting)
        )
    queued_end = max(span_start, min(run_start, span_end))
    return {
        "queued": [(span_start, queued_end)],
        "model_ttft": ttft_ivs,
        "model_generating": gen_ivs,
        "tool_exec": tool_ivs,
        "peer_wait": peer_ivs,
    }, observed


def _coverage_level(
    models: Sequence[_ModelSpan],
    tools: Sequence[_ToolSpan],
    has_execution: bool,
    ttft_observed: int,
) -> str:
    if not has_execution:
        return "task_row_only"
    if ttft_observed < len(models):
        return "partial_ttft"
    return "measured"


def _detail_lists(
    models: Sequence[_ModelSpan],
    tools: Sequence[_ToolSpan],
    children: Sequence[TaskRecord],
) -> dict[str, Any]:
    attempts = [
        {
            "step": m.step,
            "attempt": m.attempt,
            "status": m.status,
            "model": m.model,
            "start": _iso(m.start),
            "end": _iso(m.end),
            "duration_ms": round(m.end - m.start, 2),
            "ttft_ms": round(m.ttft_ms, 2) if m.ttft_ms is not None else None,
            "error": m.error,
        }
        for m in models[-_MAX_TIMELINE_SEGMENTS:]
    ]
    tool_calls = [
        {
            "name": tool.name,
            "call_id": tool.call_id,
            "start": _iso(tool.start),
            "end": _iso(tool.end),
            "duration_ms": round(tool.end - tool.start, 2),
            "is_error": tool.is_error,
        }
        for tool in tools[-_MAX_TIMELINE_SEGMENTS:]
    ]
    kids = [
        {
            "task_id": c.task_id,
            "specialist": str(c.specialist),
            "status": c.status.value,
            "start": c.created_at,
            "end": c.updated_at,
        }
        for c in children[:64]
    ]
    return {"attempts": attempts, "tool_calls": tool_calls, "children": kids}


def build_task_timeline(
    task: TaskRecord,
    *,
    traces: Sequence[Any] = (),
    output_events: Sequence[OutputEvent] = (),
    children: Sequence[TaskRecord] = (),
    now_ms: float | None = None,
    raw_events: Sequence[Any] = (),
) -> dict[str, Any]:
    """Build a wall-clock-partitioned phase timeline for one task."""
    payload, _parts = build_task_timeline_with_parts(
        task,
        traces=traces,
        output_events=output_events,
        children=children,
        now_ms=now_ms,
        raw_events=raw_events,
    )
    return payload


def _raw_turn_starts(raw_events: Sequence[Any]) -> list[float]:
    return [
        ts
        for ev in raw_events
        if str(getattr(ev, "event_type", "") or "") == "turn/start"
        for ts in (parse_ts_ms(str(getattr(ev, "occurred_at", "") or "")),)
        if ts > 0
    ]


_EXEC_OUTPUT_KINDS = frozenset(
    {"step", "text_delta", "final", "error", "need_decision", "agent_report"}
)


def _resolve_run_start(
    task: TaskRecord,
    *,
    turn_starts: Sequence[float],
    exec_ts: Sequence[float],
    oe_start: float | None,
    span_start: float,
    span_end: float,
) -> float:
    """task_started is emitted at enqueue time, not execution start. Move
    run_start forward only on real execution signals (turn/start or step /
    delta / final events); tasks that never executed stay queued to span_end."""
    if turn_starts:
        return min(turn_starts)
    if exec_ts:
        return min(exec_ts)
    if task.status == TaskStatus.QUEUED or task.stop_reason:
        return span_end
    if oe_start is not None:
        return oe_start
    return span_start


def _open_tool_spans(
    raw_events: Sequence[Any],
    span_end: float,
    *,
    terminal: bool,
    output_events: Sequence[OutputEvent] = (),
) -> list[_ToolSpan]:
    """In-flight tool/call events without a closing tool/result yet.

    Only non-terminal running tasks extend open tools to the live window end;
    for terminal (e.g. INTERRUPTED) tasks clamp to the last recorded event so
    post-crash downtime is never fabricated as tool_exec.
    """
    open_tools: dict[tuple[int, int, str], _ToolSpan] = {}
    final_ts = (
        max(
            max(
                (
                    parse_ts_ms(str(getattr(ev, "occurred_at", "") or ""))
                    for ev in raw_events
                ),
                default=0.0,
            ),
            max(
                (parse_ts_ms(oe.created_at) for oe in output_events),
                default=0.0,
            ),
        )
        if terminal
        else 0.0
    )
    for ev in raw_events:
        ts = parse_ts_ms(str(getattr(ev, "occurred_at", "") or ""))
        et = str(getattr(ev, "event_type", "") or "")
        if et not in ("tool/call", "tool/result", "reconciliation/result"):
            continue
        payload = getattr(ev, "payload", None)
        if not isinstance(payload, Mapping):
            continue
        key = (
            int(getattr(ev, "turn", 0) or 0),
            int(getattr(ev, "step", 0) or 0),
            str(payload.get("call_id") or ""),
        )
        if et == "tool/call":
            if ts > 0:
                upper = final_ts if final_ts > 0 else ts
                end = (
                    span_end if not terminal else max(ts, min(upper, span_end))
                )
                open_tools[key] = _ToolSpan(
                    name=str(payload.get("name") or ""),
                    call_id=key[2],
                    start=ts,
                    end=end,
                    is_error=False,
                )
        else:
            open_tools.pop(key, None)
    return list(open_tools.values())


def build_task_timeline_with_parts(
    task: TaskRecord,
    *,
    traces: Sequence[Any] = (),
    output_events: Sequence[OutputEvent] = (),
    children: Sequence[TaskRecord] = (),
    now_ms: float | None = None,
    raw_events: Sequence[Any] = (),
) -> tuple[dict[str, Any], dict[str, list[tuple[float, float]]]]:
    """Build the task payload plus full untruncated phase intervals."""
    now = parse_ts_ms(now_iso()) if now_ms is None else now_ms
    span_start = parse_ts_ms(task.created_at)
    terminal = task.status in TASK_TERMINAL_STATUSES
    end_raw = parse_ts_ms(task.updated_at) if terminal else now
    span_end = max(span_start, end_raw)
    models, tools, turns = _extract_spans(traces)
    live_open = not terminal and task.status != TaskStatus.QUEUED
    tools.extend(
        _open_tool_spans(
            raw_events,
            span_end,
            terminal=not live_open,
            output_events=output_events,
        )
    )
    oe_start, approval_spans = _output_window(output_events, span_end)
    turn_starts = [s for s, _e, _st in turns if s > 0]
    if not turn_starts and raw_events:
        turn_starts = _raw_turn_starts(raw_events)
    exec_ts = [
        ts
        for ev in output_events
        if ev.kind in _EXEC_OUTPUT_KINDS
        for ts in (parse_ts_ms(ev.created_at),)
        if ts > 0
    ]
    has_execution = bool(turn_starts or exec_ts or models or tools)
    run_start = _resolve_run_start(
        task,
        turn_starts=turn_starts,
        exec_ts=exec_ts,
        oe_start=oe_start,
        span_start=span_start,
        span_end=span_end,
    )

    retry_pairs = _retry_pairs(models)
    raw, ttft_observed = _collect_phase_intervals(
        models, tools, children, output_events, span_start, span_end, run_start
    )
    parts = _partition_phases(raw, (span_start, span_end))
    term = _termination(task)
    wall_ms = max(0.0, span_end - span_start)
    phases: dict[str, Any] = {
        name: _phase_payload(parts[name], share=_share(parts[name], wall_ms))
        for name in PHASE_ORDER
        if name != "unobserved"
    }
    phases["unobserved"] = {
        "wall_ms": round(union_ms(parts["unobserved"]), 2),
        "share": _share(parts["unobserved"], wall_ms),
        "segment_count": len(parts["unobserved"]),
        "segments": [
            _seg(
                s,
                e,
                reason=_gap_reason(s, e, retry_pairs, approval_spans, term),
            )
            for s, e in parts["unobserved"][-_MAX_TIMELINE_SEGMENTS:]
        ],
    }
    level = _coverage_level(models, tools, has_execution, ttft_observed)
    return {
        "ok": True,
        "task_id": task.task_id,
        "thread_key": task.thread_key,
        "specialist": str(task.specialist),
        "kind": task.kind.value,
        "status": task.status.value,
        "span": {
            "start": _iso(span_start),
            "end": _iso(span_end),
            "wall_ms": round(wall_ms, 2),
            "ongoing": not terminal,
        },
        "phases": phases,
        **_detail_lists(models, tools, children),
        "retries": _collect_retries(models),
        "explanation": {
            "termination": term,
            "stop_reason": task.stop_reason,
            "wake_retries": task.wake_retries,
            "notes": _build_notes(task, term, level, models, ttft_observed),
            "coverage": {
                "level": level,
                "model_calls": len(models),
                "ttft_observed_calls": ttft_observed,
                "tool_calls": len(tools),
                "children": len(children),
            },
        },
    }, parts


def now_iso() -> str:
    from datetime import UTC

    return datetime.now(UTC).isoformat()


def _build_notes(
    task: TaskRecord,
    term: str,
    level: str,
    models: Sequence[_ModelSpan],
    ttft_observed: int,
) -> list[str]:
    notes: list[str] = []
    if level == "task_row_only":
        notes.append(
            "No persisted turn telemetry for this task (legacy or purged); "
            "only task lifecycle bounds are shown."
        )
    elif ttft_observed < len(models):
        notes.append(
            f"TTFT observed for {ttft_observed}/{len(models)} model calls; "
            "calls without streaming deltas are attributed to model_generating."
        )
    if term == "user_stopped":
        notes.append(f"Stopped by user ({task.stop_reason}).")
    elif term == "parent_cancelled":
        notes.append("Cancelled along with its parent task (parent_cancel).")
    elif term == "approval_rejected":
        notes.append(
            "Stopped because the approval request was rejected (approval_reject)."
        )
    elif term == "process_interrupted":
        notes.append(
            "Turn was interrupted (e.g. daemon restart or crash before final); "
            "post-event gap is marked unobserved."
        )
    if task.wake_retries:
        notes.append(f"Async reply wake retried {task.wake_retries} time(s).")
    return notes


def build_thread_timeline(
    task_timelines: Sequence[Mapping[str, Any]],
    *,
    task_parts: Sequence[Mapping[str, Sequence[tuple[float, float]]]]
    | None = None,
) -> dict[str, Any]:
    """Aggregate task timelines into a thread-level precedence union.

    When ``task_parts`` is supplied, aggregation uses the full untruncated
    per-task phase intervals so tasks with >200 segments do not have their
    early spans silently misclassified as thread-level unobserved time.
    """
    if not task_timelines:
        return {
            "ok": True,
            "tasks": [],
            "span": {"start": "", "end": "", "wall_ms": 0.0},
            "phases": {name: _phase_payload(()) for name in PHASE_ORDER},
        }
    starts = [parse_ts_ms(t["span"]["start"]) for t in task_timelines]
    ends = [parse_ts_ms(t["span"]["end"]) for t in task_timelines]
    span = (min(starts), max(ends))
    raw: dict[str, list[tuple[float, float]]] = {
        name: [] for name in PHASE_ORDER if name != "unobserved"
    }
    for idx, tl in enumerate(task_timelines):
        for name in raw:
            if task_parts is not None:
                raw[name].extend(task_parts[idx].get(name, ()))
            else:
                raw[name].extend(
                    (parse_ts_ms(s["start"]), parse_ts_ms(s["end"]))
                    for s in tl["phases"][name]["segments"]
                )
    parts = _partition_phases(raw, span)
    wall_ms = max(0.0, span[1] - span[0])
    return {
        "ok": True,
        "span": {
            "start": _iso(span[0]),
            "end": _iso(span[1]),
            "wall_ms": round(wall_ms, 2),
        },
        "phases": {
            name: _phase_payload(
                parts[name],
                share=round(union_ms(parts[name]) / wall_ms, 4)
                if wall_ms
                else 0.0,
            )
            for name in PHASE_ORDER
        },
        "tasks": [
            {
                "task_id": t["task_id"],
                "specialist": t["specialist"],
                "status": t["status"],
                "span": t["span"],
                "phases": {
                    k: {"wall_ms": v["wall_ms"], "share": v["share"]}
                    for k, v in t["phases"].items()
                },
                "explanation": t["explanation"],
            }
            for t in task_timelines
        ],
    }


def _task_input_id_candidates(task: TaskRecord) -> tuple[str, ...]:
    from nika.contracts import TaskKind

    keys = (
        (task.task_id, task.origin_call_id, task.origin_event_id)
        if task.kind == TaskKind.CONSULT
        else (task.origin_call_id, task.origin_event_id, task.task_id)
    )
    out: list[str] = []
    for raw in keys:
        val = str(raw or "").strip()
        if val and val not in out:
            out.append(val)
    return tuple(out)


def _scan_accepted_window(
    conn: sqlite3.Connection,
    session_id: str,
    wanted: set[str],
    found: dict[str, int],
    window: tuple[str, str] | None,
) -> None:
    import json

    if window is None:
        cursor = conn.execute(
            "SELECT turn, payload_json FROM session_events "
            "WHERE session_id = ? AND event_type = 'input/accepted' "
            "ORDER BY seq ASC",
            (session_id,),
        )
    else:
        cursor = conn.execute(
            "SELECT turn, payload_json FROM session_events "
            "WHERE session_id = ? AND event_type = 'input/accepted' "
            "AND occurred_at >= ? AND occurred_at <= ? ORDER BY seq ASC",
            (session_id, window[0], window[1]),
        )
    for turn, raw_json in cursor:
        if not any(iid in raw_json for iid in wanted):
            continue
        iid = str(json.loads(raw_json).get("input_id") or "").strip()
        if iid in wanted and iid not in found:
            found[iid] = int(turn)
            if len(found) == len(wanted):
                break


def _session_accepted_turns(
    conn: sqlite3.Connection,
    session_id: str,
    wanted: set[str],
    window: tuple[str, str] | None,
) -> dict[str, int]:
    """Resolve input_id -> earliest turn via the (session_id, seq) PK.

    First scans the tasks' time slice (with substring prefilter and early
    exit); any input_id missed due to clock skew or steer-merged earlier
    turns falls back to a PK-ordered session scan for just those ids.
    """
    if not session_id or not wanted:
        return {}
    found: dict[str, int] = {}
    try:
        if window is None:
            _scan_accepted_window(conn, session_id, wanted, found, None)
            return found
        _scan_accepted_window(conn, session_id, wanted, found, window)
        missing = wanted - found.keys()
        if missing:
            _scan_accepted_window(conn, session_id, missing, found, None)
    except sqlite3.OperationalError as exc:
        if "no such table: session_events" in str(exc):
            return {}
        raise
    return found


def _session_window_iso(tasks: Sequence[TaskRecord]) -> tuple[str, str] | None:
    los = [parse_ts_ms(t.created_at) for t in tasks if t.created_at]
    his = [parse_ts_ms(t.updated_at) for t in tasks if t.updated_at]
    if not los:
        return None
    return (
        format_ts_ms(max(0.0, min(los) - 300_000.0)),
        format_ts_ms(max(his or los) + 300_000.0),
    )


def find_turn_ranges_by_input_id(
    conn: sqlite3.Connection, tasks: Sequence[TaskRecord]
) -> dict[str, tuple[int, int] | None]:
    """Resolve each task's session turn range via its INPUT_ACCEPTED input_id.

    Batched per session using the (session_id, seq) primary key narrowed by
    the tasks' time window — never a per-task full-table scan, never a fuzzy
    timestamp/anchor guess. Tasks with no matching accepted input (e.g.
    cancelled while queued or legacy) map to None.
    """
    by_session: dict[str, list[TaskRecord]] = {}
    for task in tasks:
        if task.status == TaskStatus.QUEUED:
            # Queued tasks have not entered the agent loop yet, so there is no
            # input/accepted event to find (avoid a full-session scan).
            continue
        if task.session_id and _task_input_id_candidates(task):
            by_session.setdefault(task.session_id, []).append(task)
    accepted: dict[str, dict[str, int]] = {}
    for sid, group in by_session.items():
        wanted = {iid for t in group for iid in _task_input_id_candidates(t)}
        accepted[sid] = _session_accepted_turns(
            conn, sid, wanted, _session_window_iso(group)
        )
    result: dict[str, tuple[int, int] | None] = {}
    for task in tasks:
        mapping = accepted.get(task.session_id, {})
        turn = next(
            (
                mapping[iid]
                for iid in _task_input_id_candidates(task)
                if iid in mapping
            ),
            None,
        )
        result[task.task_id] = (turn, turn) if turn is not None else None
    return result
