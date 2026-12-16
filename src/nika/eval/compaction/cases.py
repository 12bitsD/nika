"""Read-only SQLite case exporter and pre-compaction surface reconstructor.

Spec / Ownership:
- Opens `nika.db` strictly read-only (`mode=ro` + `PRAGMA query_only=ON`).
- Rebuilds the exact pre-compaction surface (previous epoch + its retained
  tail + subsequent surface events), the historical baseline output, and the
  next 3 user messages after compaction.
- Redacts secrets via `nika.redaction.redact_secrets` before JSON/JSONL export.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from nextloop import Event, EventType, SurfaceOp
from nextloop.events.codec import SURFACE_LOG_INCLUDED_SQL
from nextloop.events.project import latest_ledger
from nextloop.events.upcast import upcast_event

from nika.core.compaction_v2 import build_compaction_index
from nika.redaction import redact_secrets


@dataclass(frozen=True)
class CuratedCaseSpec:
    case_id: str
    session_id: str
    compaction_seq: int
    scenario: str
    focus: str


CURATED_COMPACTION_CASES: tuple[CuratedCaseSpec, ...] = (
    CuratedCaseSpec(
        "C01",
        "sess_2f5282a8270f4d94973e08786e9efe0c",
        1301,
        "多分身编排 + 在途任务追踪",
        "基准漏记刚派出的在途 coder task_id；需保留未闭合句柄",
    ),
    CuratedCaseSpec(
        "C02",
        "sess_987e2b99c7454d2691ed1946dde58adf",
        10302,
        "多分支链式压缩（第 3 次）",
        "基准 Ledger 限定旧 PR3 工作树，与 Summary 当前 integration 工作树冲突",
    ),
    CuratedCaseSpec(
        "C03",
        "sess_987e2b99c7454d2691ed1946dde58adf",
        2665,
        "长编码返工 + 崩溃恢复衔接",
        "长编码会话关键文件与测试进度保持",
    ),
    CuratedCaseSpec(
        "C04",
        "sess_6a2512b9e7304d0da49f5d9ba84c7dc5",
        1301,
        "用户强约束纠偏 + 多分身协作",
        "基准把表达偏好与考场座位等易变事实冻结进 Ledger",
    ),
    CuratedCaseSpec(
        "C05",
        "sess_2c46e45bccb349329945fea7fa6a96c0",
        6834,
        "超长编码 + 连续多次压缩",
        "基准 Ledger 只增不减，已完成工作树禁令残留",
    ),
    CuratedCaseSpec(
        "C06",
        "sess_e9de109555554c20a1b884585a61b8ac",
        6475,
        "多 PR 接力 + Skill 路由迭代",
        "已合并 PR 的旧约束未标记完成或 REVOKED",
    ),
    CuratedCaseSpec(
        "C07",
        "sess_3080476d7a5b4a69857e9cc84aee0ff7",
        4594,
        "长文档/HTML 工具输出密集任务",
        "不同阶段旧路径约束混杂，需限定作用域",
    ),
    CuratedCaseSpec(
        "C08",
        "sess_7b6087a9795349039f384180b4d743de",
        5497,
        "安全/前端调试（正例对照）",
        "安全红线与 PR 暂缓约束需逐条保留",
    ),
    CuratedCaseSpec(
        "C09",
        "sess_4e40083d181a49cb979da30c537f5942",
        3820,
        "多 worktree 并行评审修复",
        "多活跃 worktree 精确路径与 PR 待办拆分",
    ),
    CuratedCaseSpec(
        "C10",
        "sess_a234f747026f4851b2d481ed13187bd9",
        1556,
        "跨压缩边界的异步分身回包（正例）",
        "两个在途异步 task_id 与决策门槛保持",
    ),
    CuratedCaseSpec(
        "C11",
        "sess_f81ee936e48c4a42bccde41d96b07f1d",
        3395,
        "RSI 云端 trace 基准 + 安全返工（备选）",
        "关键 SHA 与门禁阈值精确回忆",
    ),
)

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
) -> list[Event]:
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


def redact_value(value: Any) -> Any:
    """Recursively redact secrets in nested JSON-compatible structures."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        return {
            redact_secrets(str(k)): redact_value(v) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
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

    prev_epochs = _fetch_events(
        conn,
        session_id,
        "seq < ? AND surface_op = 'epoch'",
        (compaction_seq,),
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
    )[-5:]
    attempt = next(
        (
            a
            for a in reversed(attempts)
            if a.payload.get("purpose") == "compaction"
        ),
        attempts[-1] if attempts else None,
    )
    post_users = _fetch_events(
        conn,
        session_id,
        "seq > ? AND event_type = 'user/message'",
        (compaction_seq,),
    )[:3]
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
        "retained_from_seq": retained_from_seq if isinstance(retained_from_seq, int) else None,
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
            "finish_reason": str(attempt.payload.get("finish_reason") or "unknown") if attempt else "unknown",
            "usage": dict(attempt.payload.get("usage") or {}) if attempt else {},
            "duration_ms": float(attempt.payload.get("duration_ms") or 0.0) if attempt else 0.0,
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
    redacted = redact_value(case)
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
    """Single-case export entry point (also reusable by the Web collect API)."""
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


def export_curated_cases(
    db_path: str | Path,
    out_dir: str | Path,
    *,
    session_id: str | None = None,
    compaction_seq: int | None = None,
) -> list[dict[str, Any]]:
    """Export curated cases (or one explicit session/seq) to JSON + JSONL."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    conn = open_readonly_db(db_path)
    exported: list[dict[str, Any]] = []
    try:
        if session_id is not None or compaction_seq is not None:
            if session_id is None or compaction_seq is None:
                raise ValueError("Both session_id and compaction_seq are required")
            case = reconstruct_compaction_case(
                conn, session_id, compaction_seq
            )
            _atomic_write_text(
                target_dir / f"{case['case_id']}.json",
                json.dumps(case, ensure_ascii=False, indent=2) + "\n",
            )
            exported.append(case)
        else:
            for spec in CURATED_COMPACTION_CASES:
                exists = conn.execute(
                    "SELECT 1 FROM session_events "
                    "WHERE session_id = ? AND seq = ? AND event_type = 'compaction'",
                    (spec.session_id, spec.compaction_seq),
                ).fetchone()
                if exists is None:
                    continue
                case = reconstruct_compaction_case(
                    conn,
                    spec.session_id,
                    spec.compaction_seq,
                    case_id=spec.case_id,
                    scenario=spec.scenario,
                    focus=spec.focus,
                )
                _atomic_write_text(
                    target_dir / f"{spec.case_id}.json",
                    json.dumps(case, ensure_ascii=False, indent=2) + "\n",
                )
                exported.append(case)
    finally:
        conn.close()
    if exported:
        _atomic_write_text(
            target_dir / "cases.jsonl",
            "".join(
                json.dumps(c, ensure_ascii=False) + "\n" for c in exported
            ),
        )
    return exported


def load_exported_cases(path: str | Path) -> list[dict[str, Any]]:
    """Load cases from an exported JSONL file, JSON array, or directory of JSONs."""
    src = Path(path)
    if src.is_dir():
        jsonl = src / "cases.jsonl"
        if jsonl.is_file():
            return load_exported_cases(jsonl)
        cases: list[dict[str, Any]] = []
        for item in sorted(src.glob("*.json")):
            data = json.loads(item.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "pre_surface" in data:
                cases.append(data)
        return cases
    text = src.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if src.suffix == ".jsonl":
        return [
            json.loads(line)
            for line in text.splitlines()
            if line.strip()
        ]
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        return [parsed]
    return []
