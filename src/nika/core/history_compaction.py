"""Lossless replay event compaction (pure; shared by storage and runtime)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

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


def _merged_task_deltas(
    entries: list[tuple[OutputEvent, list[str]]],
) -> OutputEvent:
    last_ev = entries[-1][0]
    parts = ["".join(chunks).rstrip("\n") for _ev, chunks in entries]
    body = "\n\n".join(p for p in parts if p)
    return replace(
        last_ev,
        payload={"step": int(last_ev.payload.get("step") or 0), "delta": body},
    )


def _merged_deltas(
    deltas: dict[tuple[str, int], tuple[OutputEvent, list[str]]],
) -> list[OutputEvent]:
    by_task: dict[str, list[tuple[OutputEvent, list[str]]]] = {}
    for (tid, _step), entry in deltas.items():
        by_task.setdefault(tid, []).append(entry)
    merged = [
        _merged_task_deltas(entries) for entries in by_task.values()
    ]
    return [ev for ev in merged if ev.payload["delta"]]


class _EventCompactor:
    def __init__(
        self, *, live_task_ids: frozenset[str] = frozenset()
    ) -> None:
        self.kept: list[OutputEvent] = []
        self.tool_steps: dict[tuple[str, int, int], OutputEvent] = {}
        self.state_steps: dict[tuple[str, int], OutputEvent] = {}
        self.deltas: dict[tuple[str, int], tuple[OutputEvent, list[str]]] = {}
        self.live_task_ids = live_task_ids
        self.live_deltas: dict[
            tuple[str, int, int], tuple[OutputEvent, OutputEvent, list[str]]
        ] = {}

    def add_step(self, ev: OutputEvent) -> None:
        p = ev.payload
        snum = int(p.get("step") or 0)
        if p.get("channel") == "tool_call" and not p.get("tools"):
            idx = int(p.get("index") or 0)
            self.tool_steps[(ev.task_id, snum, idx)] = ev
        else:
            key = (ev.task_id, snum)
            prev = self.state_steps.get(key)
            if (
                prev is not None
                and prev.payload.get("tools")
                and not p.get("tools")
            ):
                ev = replace(
                    ev, payload={**p, "tools": prev.payload["tools"]}
                )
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
        step_key = (ev.task_id, snum)
        _prev, chunks = self.deltas.get(step_key, (ev, []))
        chunks.append(chunk)
        self.deltas[step_key] = (ev, chunks)

    def add(self, ev: OutputEvent) -> None:
        if ev.kind == "step":
            self.add_step(ev)
        elif ev.kind == "text_delta":
            self.add_delta(ev)
        else:
            self.kept.append(ev)

    def finish(self) -> list[OutputEvent]:
        out = list(self.kept)
        for (tid, snum, _idx), ev in self.tool_steps.items():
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
