"""Read-only SQLite reconstruction and redacted export of compaction cases.

Spec / Ownership:
- Opens `nika.db` strictly read-only (`mode=ro` + `PRAGMA query_only=ON`).
- Rebuilds the exact pre-compaction surface (previous epoch + its retained
  tail + subsequent surface events), the historical baseline output, and the
  next 3 user messages after compaction.
- Redacts secrets via `nika.redaction.redact_secrets` before JSON export.
  Shared by the Web Dashboard archive API and the offline eval suite.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote

from nextloop import Event, EventType, SurfaceOp
from nextloop.events.codec import SURFACE_LOG_INCLUDED_SQL
from nextloop.events.project import latest_ledger
from nextloop.events.upcast import upcast_event

from nika.core.compaction_v2 import build_compaction_index
from nika.redaction import redact_secrets

_EVENT_COLUMNS = (
    "session_id, seq, turn, step, attempt, writer_epoch, event_id, "
    "event_type, surface_op, payload_json, occurred_at, schema_version"
)
_SURFACE_FILTER = (
    "(surface_op != 'none' "
    f"OR event_type IN ({SURFACE_LOG_INCLUDED_SQL}))"
)


def open_readonly_db(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite database strictly read-only via URI `mode=ro`."""
    resolved = Path(db_path).expanduser().resolve()
    uri = f"file:{quote(resolved.as_posix(), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _row_to_event(row: sqlite3.Row) -> Event:
    event = Event(
        session_id=str(row["session_id"]),
        seq=int(row["seq"]),
        turn=int(row["turn"]),
        step=int(row["step"]),
        attempt=int(row["attempt"]),
        writer_epoch=int(row["writer_epoch"]),
        event_id=str(row["event_id"]),
        event_type=EventType(str(row["event_type"])),
        surface_op=SurfaceOp(str(row["surface_op"])),
        payload=json.loads(str(row["payload_json"])),
        occurred_at=str(row["occurred_at"]),
        schema_version=str(row["schema_version"]),
    )
    return upcast_event(event)


def _fetch_events(
    conn: sqlite3.Connection,
    session_id: str,
    where: str,
    params: Sequence[Any],
    *,
    tail_limit: int | None = None,
    head_limit: int | None = None,
) -> list[Event]:
    if tail_limit is not None:
        rows = conn.execute(
            "SELECT * FROM ("
            f"SELECT {_EVENT_COLUMNS} FROM session_events "
            f"WHERE session_id = ? AND {where} ORDER BY seq DESC LIMIT ?"
            ") ORDER BY seq",
            (session_id, *params, tail_limit),
        ).fetchall()
    elif head_limit is not None:
        rows = conn.execute(
            f"SELECT {_EVENT_COLUMNS} FROM session_events "
            f"WHERE session_id = ? AND {where} ORDER BY seq LIMIT ?",
            (session_id, *params, head_limit),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {_EVENT_COLUMNS} FROM session_events "
            f"WHERE session_id = ? AND {where} ORDER BY seq",
            (session_id, *params),
        ).fetchall()
    return [_row_to_event(row) for row in rows]


def _event_to_dict(event: Event) -> dict[str, Any]:
    return {
        "session_id": event.session_id,
        "seq": event.seq,
        "turn": event.turn,
        "step": event.step,
        "attempt": event.attempt,
        "writer_epoch": event.writer_epoch,
        "event_id": event.event_id,
        "event_type": event.event_type.value,
        "surface_op": event.surface_op.value,
        "payload": dict(event.payload),
        "occurred_at": event.occurred_at,
        "schema_version": event.schema_version,
    }


def events_from_export(case_data: Mapping[str, Any]) -> tuple[Event, ...]:
    """Rehydrate pre-compaction surface `Event`s from an exported case dict."""
    raw_events = case_data.get("pre_surface")
    if not isinstance(raw_events, list):
        return ()
    events: list[Event] = []
    for item in raw_events:
        if not isinstance(item, Mapping):
            continue
        payload = item.get("payload")
        events.append(
            Event(
                session_id=str(item["session_id"]),
                seq=int(item["seq"]),
                turn=int(item["turn"]),
                step=int(item["step"]),
                attempt=int(item["attempt"]),
                writer_epoch=int(item["writer_epoch"]),
                event_id=str(item["event_id"]),
                event_type=EventType(str(item["event_type"])),
                surface_op=SurfaceOp(str(item["surface_op"])),
                payload=payload if isinstance(payload, Mapping) else {},
                occurred_at=str(item.get("occurred_at") or ""),
                schema_version=str(item.get("schema_version") or "2.0"),
            )
        )
    return tuple(events)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        return {
            redact_secrets(str(k)): _redact_value(v) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_value(v) for v in value]
    return value


def _message_content(event: Event) -> str:
    msg = event.payload.get("message")
    if isinstance(msg, Mapping):
        content = msg.get("content")
        if isinstance(content, str):
            return content
    return ""


def reconstruct_compaction_case(
    conn: sqlite3.Connection,
    session_id: str,
    compaction_seq: int,
    *,
    case_id: str = "",
    scenario: str = "",
    focus: str = "",
) -> dict[str, Any]:
    """Rebuild pre-compaction input, historical output, and follow-up messages."""
    targets = _fetch_events(
        conn,
        session_id,
        "seq = ? AND event_type = 'compaction'",
        (compaction_seq,),
    )
    if not targets:
        raise ValueError(
            f"No compaction event found for session={session_id} seq={compaction_seq}"
        )
    target = targets[0]
    if target.payload.get("trigger") == "clear":
        raise ValueError("not_a_compaction_event")

    prev_epochs = _fetch_events(
        conn,
        session_id,
        "seq < ? AND surface_op = 'epoch'",
        (compaction_seq,),
        tail_limit=1,
    )
    pre_surface: list[Event] = []
    prev_compaction_seq: int | None = None
    if prev_epochs:
        prev = prev_epochs[-1]
        prev_compaction_seq = prev.seq
        retained_from = prev.payload.get("retained_from_seq")
        retained: list[Event] = []
        if isinstance(retained_from, int) and not isinstance(retained_from, bool):
            retained = _fetch_events(
                conn,
                session_id,
                f"seq >= ? AND seq < ? AND surface_op != 'epoch' AND {_SURFACE_FILTER}",
                (retained_from, prev.seq),
            )
        middle = _fetch_events(
            conn,
            session_id,
            f"seq > ? AND seq < ? AND {_SURFACE_FILTER}",
            (prev.seq, compaction_seq),
        )
        pre_surface = [prev, *retained, *middle]
    else:
        pre_surface = _fetch_events(
            conn,
            session_id,
            f"seq < ? AND {_SURFACE_FILTER}",
            (compaction_seq,),
        )

    attempts = _fetch_events(
        conn,
        session_id,
        "seq < ? AND event_type = 'assistant/attempt'",
        (compaction_seq,),
        tail_limit=5,
    )
    attempt = next(
        (
            a
            for a in reversed(attempts)
            if a.payload.get("purpose") == "compaction"
        ),
        None,
    )
    post_users = _fetch_events(
        conn,
        session_id,
        "seq > ? AND event_type = 'user/message'",
        (compaction_seq,),
        head_limit=3,
    )
    prior_ledger = latest_ledger(pre_surface)
    index = build_compaction_index(pre_surface, prior_ledger)
    retained_from_seq = target.payload.get("retained_from_seq")
    source_seqs = target.payload.get("source_seqs")
    payload_bytes = sum(
        len(json.dumps(dict(e.payload), ensure_ascii=False).encode("utf-8"))
        for e in pre_surface
    )

    case: dict[str, Any] = {
        "schema_version": "1.0",
        "case_id": case_id or f"{session_id}_{compaction_seq}",
        "session_id": session_id,
        "compaction_seq": compaction_seq,
        "turn": target.turn,
        "scenario": scenario,
        "focus": focus,
        "prev_compaction_seq": prev_compaction_seq,
        "source_seqs": source_seqs if isinstance(source_seqs, list) else [],
        "retained_from_seq": (
            retained_from_seq if isinstance(retained_from_seq, int) else None
        ),
        "pre_surface_event_count": len(pre_surface),
        "pre_surface_payload_bytes": payload_bytes,
        "prior_ledger": prior_ledger or "",
        "active_handles": {
            "task_ids": list(index.handles.task_ids),
            "job_ids": list(index.handles.job_ids),
            "workdirs": list(index.handles.workdirs),
            "branches": list(index.handles.branches),
            "prs": list(index.handles.prs),
        },
        "prior_ledger_entries": [
            {"cid": e.cid, "text": e.text, "revoked": e.revoked}
            for e in index.prior_entries
        ],
        "baseline": {
            "attempt_seq": attempt.seq if attempt is not None else None,
            "output": str(attempt.payload.get("output") or "") if attempt else "",
            "finish_reason": (
                str(attempt.payload.get("finish_reason") or "unknown")
                if attempt
                else "unknown"
            ),
            "usage": dict(attempt.payload.get("usage") or {}) if attempt else {},
            "duration_ms": (
                float(attempt.payload.get("duration_ms") or 0.0) if attempt else 0.0
            ),
            "model": attempt.payload.get("model") if attempt else None,
            "summary": str(target.payload.get("summary") or ""),
            "ledger": str(target.payload.get("ledger") or ""),
            "telemetry": {
                k: v
                for k, v in target.payload.items()
                if k not in ("summary", "ledger", "source_seqs")
            },
        },
        "post_compaction_user_messages": [
            {
                "seq": e.seq,
                "turn": e.turn,
                "occurred_at": e.occurred_at,
                "content": _message_content(e),
            }
            for e in post_users
        ],
        "pre_surface": [_event_to_dict(e) for e in pre_surface],
    }
    redacted = _redact_value(case)
    return redacted if isinstance(redacted, dict) else case


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(text)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def export_compaction_case(
    db_path: str | Path,
    session_id: str,
    compaction_seq: int,
    *,
    out_path: str | Path | None = None,
    case_id: str = "",
    scenario: str = "",
    focus: str = "",
) -> dict[str, Any]:
    """Single-case redacted export entry point (used by Dashboard and eval)."""
    conn = open_readonly_db(db_path)
    try:
        case = reconstruct_compaction_case(
            conn,
            session_id,
            compaction_seq,
            case_id=case_id,
            scenario=scenario,
            focus=focus,
        )
    finally:
        conn.close()
    if out_path is not None:
        _atomic_write_text(
            Path(out_path),
            json.dumps(case, ensure_ascii=False, indent=2) + "\n",
        )
    return case
