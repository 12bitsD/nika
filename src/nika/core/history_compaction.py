"""Lossless replay event compaction (pure; shared by storage and runtime)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from nika.contracts import OutputEvent

_TRANSIENT_SYNC_STATES = frozenset({"queue_updated", "running"})


def is_transient_replay_event(ev: OutputEvent) -> bool:
    """True for state_sync frames overwritten by panels or turn metadata."""
    return (
        ev.kind == "state_sync"
        and str(ev.payload.get("state") or "") in _TRANSIENT_SYNC_STATES
    )


def _final_body_task_ids(events: Sequence[OutputEvent]) -> set[str]:
    return {
        e.task_id
        for e in events
        if e.kind in ("final", "agent_report")
        and str(e.payload.get("text") or "").strip()
    }


def _skip_replay_event(
    ev: OutputEvent,
    *,
    kept_task_ids: frozenset[str] | None,
    final_body_tasks: set[str],
) -> bool:
    if kept_task_ids is not None and ev.task_id:
        if ev.task_id not in kept_task_ids:
            return True
    if ev.kind == "task_started" or is_transient_replay_event(ev):
        return True
    if ev.kind == "text_delta":
        return ev.task_id in final_body_tasks
    return False


_DeltaStream = tuple[OutputEvent, OutputEvent, list[str]]


def _delta_event(
    first_ev: OutputEvent,
    last_ev: OutputEvent,
    body: str,
) -> OutputEvent:
    # Preserve non-delta payload fields (ttft_ms / turn_ttft_ms / attempt) from
    # both the first chunk (where ttft lands) and the last chunk.
    payload: dict[str, Any] = {
        **first_ev.payload,
        **last_ev.payload,
        "step": int(last_ev.payload.get("step") or 0),
        "delta": body,
        "first_seq": first_ev.seq,
    }
    return replace(last_ev, payload=payload)


def _merged_task_deltas(streams: Sequence[_DeltaStream]) -> OutputEvent:
    body = "\n\n".join(
        part
        for part in (
            "".join(chunks).rstrip("\n") for _first, _last, chunks in streams
        )
        if part
    )
    return _delta_event(streams[0][0], streams[-1][1], body)


def _merged_deltas(
    deltas: dict[tuple[str, int, int], _DeltaStream],
) -> list[OutputEvent]:
    # Streams are keyed per (task, step, attempt): model steps restart `attempt`
    # at 1, so merging across steps by attempt alone would glue retries together
    # (step1/att1 + step2/att1 jumping ahead of step1/att2). Attempt-numbered
    # frames therefore stay one event per (step, attempt) with their exact text
    # (the client composes step breaks); legacy frames without attempts keep the
    # cross-step merge with a blank line between steps.
    by_task: dict[str, list[_DeltaStream]] = {}
    for (tid, _step, _attempt), stream in deltas.items():
        by_task.setdefault(tid, []).append(stream)
    merged: list[OutputEvent] = []
    for streams in by_task.values():
        streams.sort(key=lambda s: s[0].seq)
        if any(int(s[1].payload.get("attempt") or 0) for s in streams):
            merged.extend(
                _delta_event(
                    first_ev, last_ev, "".join(chunks)
                )
                for first_ev, last_ev, chunks in streams
            )
            continue
        merged.append(_merged_task_deltas(streams))
    return [ev for ev in merged if ev.payload["delta"]]


class _EventCompactor:
    def __init__(
        self, *, live_task_ids: frozenset[str] = frozenset()
    ) -> None:
        self.kept: list[OutputEvent] = []
        self.tool_steps: dict[tuple[str, int, int, int], OutputEvent] = {}
        self.state_steps: dict[tuple[str, int], OutputEvent] = {}
        self.deltas: dict[tuple[str, int, int], _DeltaStream] = {}
        self.live_task_ids = live_task_ids
        self.live_deltas: dict[tuple[str, int, int], _DeltaStream] = {}

    def add_step(self, ev: OutputEvent) -> None:
        p = ev.payload
        snum = int(p.get("step") or 0)
        attempt = int(p.get("attempt") or 0)
        if p.get("channel") == "tool_call" and not p.get("tools"):
            idx = int(p.get("index") or 0)
            self.tool_steps[(ev.task_id, snum, attempt, idx)] = ev
            return
        key = (ev.task_id, snum)
        prev = self.state_steps.get(key)
        if not attempt and prev is not None:
            # Legacy frames without attempt: bind to the attempt this
            # (task, step) is already on so ttft/tools stay on one stream.
            attempt = int(prev.payload.get("attempt") or 0) or max(
                (
                    int(k[2])
                    for k in self.tool_steps
                    if k[0] == ev.task_id and k[1] == snum
                ),
                default=0,
            )
        # Tools and TTFT belong to the attempt that produced them: they carry
        # over only between compatible attempts (same attempt, or one side is a
        # legacy attempt-less frame). A step reporting ttft_ms keeps its own.
        prev_attempt = (
            int(prev.payload.get("attempt") or 0) if prev is not None else 0
        )
        same_attempt = (
            prev_attempt == attempt or prev_attempt == 0 or attempt == 0
        )
        merged_payload = dict(p)
        if (
            prev is not None
            and prev.payload.get("tools")
            and not p.get("tools")
            and same_attempt
        ):
            merged_payload["tools"] = prev.payload["tools"]
        for field in ("ttft_ms", "turn_ttft_ms"):
            if p.get(field) is not None:
                continue
            inherited = (
                prev.payload.get(field)
                if prev is not None and same_attempt
                else None
            )
            if inherited is None:
                for (tid2, snum2, att2, _idx), tool_ev in (
                    self.tool_steps.items()
                ):
                    if (
                        tid2 == ev.task_id
                        and snum2 == snum
                        and (att2 == attempt or att2 == 0 or attempt == 0)
                        and tool_ev.payload.get(field) is not None
                    ):
                        inherited = tool_ev.payload.get(field)
                        break
            if inherited is not None:
                merged_payload[field] = inherited
        if merged_payload != dict(p):
            ev = replace(ev, payload=merged_payload)
        self.state_steps[key] = ev

    def add_delta(self, ev: OutputEvent) -> None:
        snum = int(ev.payload.get("step") or 0)
        chunk = str(ev.payload.get("delta") or "")
        if ev.task_id in self.live_task_ids:
            # Active turns still receive live SSE deltas: keep each
            # (task, step, attempt) stream separate with its true first_seq
            # and attempt so the client records an exact per-step prefix for
            # trimming straddling merged SSE replay frames.
            attempt = int(ev.payload.get("attempt") or 0)
            live_key = (ev.task_id, snum, attempt)
            first, _last, chunks = self.live_deltas.get(
                live_key, (ev, ev, [])
            )
            chunks.append(chunk)
            self.live_deltas[live_key] = (first, ev, chunks)
            return
        attempt = int(ev.payload.get("attempt") or 0)
        step_key = (ev.task_id, snum, attempt)
        prev = self.deltas.get(step_key)
        if prev is None:
            self.deltas[step_key] = (ev, ev, [chunk])
        else:
            self.deltas[step_key] = (prev[0], ev, [*prev[2], chunk])

    def add(self, ev: OutputEvent) -> None:
        if ev.kind == "step":
            self.add_step(ev)
        elif ev.kind == "text_delta":
            self.add_delta(ev)
        else:
            self.kept.append(ev)

    def finish(self) -> list[OutputEvent]:
        out = list(self.kept)
        for (tid, snum, _attempt, _idx), ev in self.tool_steps.items():
            state_ev = self.state_steps.get((tid, snum))
            if state_ev is None or ev.seq > state_ev.seq:
                out.append(ev)
        out.extend(_merged_deltas(self.deltas))
        for first_ev, last_ev, chunks in self.live_deltas.values():
            body = "".join(chunks)
            if body:
                out.append(
                    replace(
                        last_ev,
                        payload={
                            **first_ev.payload,
                            **last_ev.payload,
                            "delta": body,
                            "first_seq": first_ev.seq,
                        },
                    )
                )
        out.extend(self.state_steps.values())
        out.sort(key=lambda e: e.seq)
        return out


def compact_history_events(
    events: Sequence[OutputEvent],
    *,
    kept_task_ids: frozenset[str] | None = None,
    live_task_ids: frozenset[str] = frozenset(),
) -> list[OutputEvent]:
    """Coalesce redundant replay events while preserving rendered output."""
    final_body_tasks = _final_body_task_ids(events)
    compactor = _EventCompactor(live_task_ids=live_task_ids)
    for ev in events:
        skip = _skip_replay_event(
            ev,
            kept_task_ids=kept_task_ids,
            final_body_tasks=final_body_tasks,
        )
        if not skip:
            compactor.add(ev)
    return compactor.finish()



class TaskReplayCompactor:
    """Streaming lossless replay compactor for a single terminal task.

    Produces the exact same events as `compact_history_events` restricted to
    one task, while buffering only per-step deltas and latest step frames.
    """

    def __init__(self) -> None:
        self._compactor = _EventCompactor()
        self._has_final_body = False

    def add(self, ev: OutputEvent) -> None:
        if ev.kind in ("final", "agent_report") and str(
            ev.payload.get("text") or ""
        ).strip():
            self._has_final_body = True
        if ev.kind == "task_started" or is_transient_replay_event(ev):
            return
        self._compactor.add(ev)

    def finish(self) -> list[OutputEvent]:
        if self._has_final_body:
            self._compactor.deltas.clear()
        return self._compactor.finish()
