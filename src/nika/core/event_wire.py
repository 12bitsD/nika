"""Pure OutputEvent wire serialization shared across storage and runtime."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from nika.contracts import OutputEvent


def _serialize_event_wire(ev: Any) -> dict[str, Any]:
    return {
        "seq": ev.seq,
        "thread_key": ev.thread_key,
        "task_id": ev.task_id,
        "session_id": ev.session_id,
        "specialist": ev.specialist,
        "kind": ev.kind,
        "payload": dict(ev.payload),
        "created_at": ev.created_at,
    }


def _event_wire_dict(ev: Any) -> dict[str, Any]:
    return _serialize_event_wire(ev)


def wire_to_output_event(wire: Mapping[str, Any]) -> OutputEvent:
    """Rebuild an OutputEvent from its wire dict (for checkpoint merging)."""
    payload = wire.get("payload")
    return OutputEvent(
        seq=int(wire["seq"]),
        thread_key=str(wire.get("thread_key") or ""),
        task_id=str(wire.get("task_id") or ""),
        session_id=str(wire.get("session_id") or ""),
        specialist=str(wire.get("specialist") or ""),
        kind=str(wire["kind"]),  # type: ignore[arg-type]
        payload=dict(payload) if isinstance(payload, Mapping) else {},
        created_at=str(wire.get("created_at") or ""),
    )
