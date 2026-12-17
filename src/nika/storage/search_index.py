"""Session-event message indexing and bounded search over SQLite FTS5."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nika.contracts import normalize_source
from nika.redaction import redact_secrets

from .ledger_records import SearchHit

if TYPE_CHECKING:
    from .db import NikaLedger

logger = logging.getLogger(__name__)

MAX_QUERY_CHARS = 200
SEARCH_KINDS = frozenset(
    {"user", "assistant", "tool_call", "tool_result", "final"}
)

_SEARCH_EVENT_TYPES = (
    "user/message",
    "assistant/message",
    "tool/call",
    "tool/result",
    "final/message",
)
_MAX_DOC_CHARS = 2_048
_DOC_HEAD_CHARS = 1_536
_DOC_TAIL_CHARS = 512
_DOC_TRUNCATION_MARKER = "\n…[truncated]…\n"
_SNIPPET_BUDGET = 236
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

SEARCH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS search_docs (
    doc_id       INTEGER PRIMARY KEY,
    source_rowid INTEGER NOT NULL UNIQUE,
    thread_key   TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    session_id   TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT '',
    specialist   TEXT NOT NULL,
    kind         TEXT NOT NULL,
    turn         INTEGER NOT NULL,
    step         INTEGER NOT NULL,
    event_seq    INTEGER NOT NULL,
    occurred_at  TEXT NOT NULL,
    truncated    INTEGER NOT NULL DEFAULT 0,
    content      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS search_docs_thread_seq_idx
    ON search_docs(thread_key, doc_id DESC);
CREATE INDEX IF NOT EXISTS search_docs_task_idx
    ON search_docs(task_id, doc_id);
CREATE INDEX IF NOT EXISTS search_docs_session_idx
    ON search_docs(session_id, doc_id);

CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    content,
    content='search_docs',
    content_rowid='doc_id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS search_docs_ai AFTER INSERT ON search_docs BEGIN
    INSERT INTO search_fts(rowid, content) VALUES (new.doc_id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS search_docs_ad AFTER DELETE ON search_docs BEGIN
    INSERT INTO search_fts(search_fts, rowid, content)
    VALUES ('delete', old.doc_id, old.content);
END;

CREATE TABLE IF NOT EXISTS search_index_state (
    k TEXT PRIMARY KEY,
    v INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class _TaskOwner:
    task_id: str
    thread_key: str
    specialist: str
    source: str
    created_at: str
    prompt: str
    kind: str
    origin_event_id: str | None
    origin_call_id: str | None


def clean_search_text(text: str) -> str:
    """Strip NUL, ANSI escape sequences, and non-printable control chars."""
    if not text:
        return ""
    return _CTRL_RE.sub("", _ANSI_RE.sub("", text))


def clean_query(raw: str) -> str:
    """Normalize arbitrary user query text into a bounded literal substring."""
    return clean_search_text(raw).strip()[:MAX_QUERY_CHARS]


def _strip_skills_header(content: str) -> str:
    if content.startswith("Available Skills:\n- "):
        head, sep, rest = content.partition("\n\n")
        if sep and all(
            line.startswith("- ") for line in head.splitlines()[1:]
        ):
            return rest
    return content


def clip_doc_text(cleaned: str) -> tuple[str, int]:
    """Bound already-cleaned doc text to the index cap (head+marker+tail).

    Shared by the write path (`_prepare_doc_text`) and the offline pruner so
    both produce byte-identical stored content and the same `truncated` flag.
    """
    if len(cleaned) <= _MAX_DOC_CHARS:
        return cleaned, 0
    tail = _DOC_TAIL_CHARS - len(_DOC_TRUNCATION_MARKER)
    clipped = (
        cleaned[:_DOC_HEAD_CHARS] + _DOC_TRUNCATION_MARKER + cleaned[-tail:]
    )
    return clipped, 1


def _prepare_doc_text(raw: str) -> tuple[str, int]:
    cleaned = redact_secrets(clean_search_text(raw)).strip()
    if not cleaned:
        return "", 0
    return clip_doc_text(cleaned)


def _strip_binary_blocks(value: Any, depth: int = 0) -> Any:
    """Replace base64/image payloads with short placeholders before indexing."""
    if depth > 12:
        return ""
    if isinstance(value, str):
        if value.startswith("data:") and ";base64," in value[:96]:
            return "[inline-binary]"
        if len(value) > 512 and re.fullmatch(
            r"[A-Za-z0-9+/=\s]+", value[:512]
        ):
            try:
                base64.b64decode(value[:64] + "====", validate=False)
                return "[binary-data]"
            except Exception:  # noqa: BLE001
                return value
        return value
    if isinstance(value, Mapping):
        btype = str(value.get("type") or "")
        if btype in ("image", "image_url", "input_image", "audio"):
            label = str(value.get("name") or btype)
            return f"[{label}]"
        return {
            str(k): _strip_binary_blocks(v, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_strip_binary_blocks(v, depth + 1) for v in value[:64]]
    return value


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        if value.startswith("data:") and ";base64," in value[:96]:
            return "[inline-binary]"
        return value
    if value is None:
        return ""
    cleaned = _strip_binary_blocks(value)
    if isinstance(cleaned, str):
        return cleaned
    return json.dumps(cleaned, ensure_ascii=False)


def _extract_event_text(
    event_type: str,
    payload_json: str,
    call_names: dict[tuple[str, str], str],
    session_id: str,
) -> tuple[str, str]:
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return "", ""
    if not isinstance(payload, Mapping):
        return "", ""
    msg = payload.get("message")
    msg_map = msg if isinstance(msg, Mapping) else {}
    if event_type == "user/message":
        content = _strip_skills_header(_as_text(msg_map.get("content")))
        if content.startswith("[WorkingContext"):
            return "", ""
        return "user", content
    if event_type == "assistant/message":
        return "assistant", _as_text(msg_map.get("content"))
    if event_type == "tool/call":
        name = _as_text(payload.get("name"))
        call_id = _as_text(payload.get("call_id"))
        if call_id and name:
            call_names[(session_id, call_id)] = name
        raw_args = payload.get("arguments")
        parsed: Any = raw_args
        if isinstance(raw_args, str) and raw_args.lstrip().startswith("{"):
            try:
                parsed = json.loads(raw_args)
            except ValueError:
                parsed = raw_args
        if isinstance(parsed, Mapping):
            args = "\n".join(
                f"{k}: {_as_text(v)}" for k, v in parsed.items()
            )
        else:
            args = _as_text(raw_args)
        return "tool_call", f"{name}\n{args}"
    if event_type == "tool/result":
        outcome = payload.get("outcome")
        out_map = outcome if isinstance(outcome, Mapping) else {}
        body = _as_text(out_map.get("content")) or _as_text(
            msg_map.get("content")
        )
        call_id = _as_text(
            payload.get("call_id") or msg_map.get("tool_call_id")
        )
        name = _as_text(msg_map.get("name")) or call_names.get(
            (session_id, call_id), ""
        )
        return "tool_result", f"{name}\n{body}"
    if event_type == "final/message":
        return "final", _as_text(payload.get("content"))
    return "", ""


def _load_session_tasks(
    conn: sqlite3.Connection, session_ids: Sequence[str]
) -> dict[str, list[_TaskOwner]]:
    grouped: dict[str, list[_TaskOwner]] = {}
    for start in range(0, len(session_ids), 200):
        chunk = session_ids[start : start + 200]
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT t.task_id, t.session_id, t.thread_key, t.specialist, "
            "t.kind, t.origin_event_id, t.origin_call_id, t.created_at, "
            "t.prompt, COALESCE(th.source, 'web') AS source, th.purged_at "
            "FROM tasks t "
            "LEFT JOIN threads th ON th.thread_key = t.thread_key "
            f"WHERE t.session_id IN ({marks}) "
            "ORDER BY t.session_id, t.created_at ASC, t.rowid ASC",
            tuple(chunk),
        ).fetchall()
        for row in rows:
            if row["purged_at"] is not None:
                continue
            owner = _TaskOwner(
                task_id=str(row["task_id"]),
                thread_key=str(row["thread_key"]),
                specialist=str(row["specialist"]),
                source=str(row["source"] or "web"),
                created_at=str(row["created_at"] or ""),
                prompt=str(row["prompt"] or ""),
                kind=str(row["kind"]),
                origin_event_id=(
                    str(row["origin_event_id"])
                    if row["origin_event_id"]
                    else None
                ),
                origin_call_id=(
                    str(row["origin_call_id"])
                    if row["origin_call_id"]
                    else None
                ),
            )
            grouped.setdefault(str(row["session_id"]), []).append(owner)
    return grouped


def _load_accepted_inputs(
    conn: sqlite3.Connection,
    sid: str,
    max_turn: int,
) -> list[tuple[int, str]]:
    rows = conn.execute(
        "SELECT turn, payload_json FROM session_events "
        "WHERE session_id = ? AND event_type = 'input/accepted' "
        "AND turn <= ? ORDER BY seq ASC",
        (sid, max_turn),
    ).fetchall()
    return [(int(row["turn"]), str(row["payload_json"])) for row in rows]


def _resolve_turn_owners(
    accepted: Sequence[tuple[int, str]],
    tasks: list[_TaskOwner],
) -> dict[int, _TaskOwner]:
    by_input: dict[str, _TaskOwner] = {}
    for owner in tasks:
        primary = (
            owner.task_id
            if owner.kind == "consult"
            else (
                owner.origin_call_id
                or owner.origin_event_id
                or owner.task_id
            )
        )
        by_input.setdefault(primary, owner)
        for key in (
            owner.origin_event_id,
            owner.origin_call_id,
            owner.task_id,
        ):
            if key:
                by_input.setdefault(key, owner)
    first_input: dict[int, tuple[str, str]] = {}
    for turn, payload_json in accepted:
        if turn in first_input:
            continue
        try:
            data = json.loads(payload_json)
        except ValueError:
            continue
        if not isinstance(data, Mapping):
            continue
        first_input[turn] = (
            _as_text(data.get("input_id")),
            _as_text(data.get("content")),
        )
    owners: dict[int, _TaskOwner] = {}
    used: set[str] = set()
    unmatched_turns: list[int] = []
    for turn in sorted(first_input):
        iid, _ = first_input[turn]
        hit = by_input.get(iid)
        if hit is not None and hit.task_id not in used:
            owners[turn] = hit
            used.add(hit.task_id)
        else:
            unmatched_turns.append(turn)
    remaining = [t for t in tasks if t.task_id not in used]
    still_unmatched: list[int] = []
    for turn in unmatched_turns:
        content = first_input[turn][1]
        matched_idx = -1
        for idx, owner in enumerate(remaining):
            prompt = owner.prompt
            if prompt and (content == prompt or content.endswith(prompt)):
                matched_idx = idx
                break
        if matched_idx >= 0:
            owner = remaining.pop(matched_idx)
            owners[turn] = owner
            used.add(owner.task_id)
        else:
            still_unmatched.append(turn)
    # Forked sessions keep sequential turn numbers and task creation order.
    for turn, owner in zip(still_unmatched, remaining, strict=False):
        owners[turn] = owner
        used.add(owner.task_id)
    return owners


def _fallback_owner(
    tasks: list[_TaskOwner], occurred_at: str
) -> _TaskOwner:
    chosen = tasks[0]
    for owner in tasks:
        if owner.created_at <= occurred_at:
            chosen = owner
        else:
            break
    return chosen


def _has_session_events(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='session_events'"
        ).fetchone()
        is not None
    )


def search_backlog_size(conn: sqlite3.Connection) -> int:
    """Return unindexed session_events row span (0 when no events exist)."""
    if not _has_session_events(conn):
        return 0
    row = conn.execute(
        "SELECT COALESCE(MAX(rowid), 0) FROM session_events"
    ).fetchone()
    wm = conn.execute(
        "SELECT v FROM search_index_state WHERE k = 'session_events_rowid'"
    ).fetchone()
    return max(0, int(row[0] or 0) - (int(wm[0]) if wm else 0))


@dataclass(frozen=True)
class _SearchSnapshot:
    watermark: int
    bounded: tuple[tuple[Any, ...], ...]
    last_rowid: int
    tasks_by_sid: dict[str, list[_TaskOwner]]
    accepted_by_sid: dict[str, list[tuple[int, str]]]
    prior_calls: dict[tuple[str, str], str]


def _snapshot_search_backlog(
    conn: sqlite3.Connection,
    *,
    max_rows: int,
    max_bytes: int,
) -> _SearchSnapshot | None:
    if max_rows <= 0:
        return None
    started_tx = not conn.in_transaction
    if started_tx:
        conn.execute("BEGIN")
    try:
        return _snapshot_search_backlog_tx(
            conn, max_rows=max_rows, max_bytes=max_bytes
        )
    finally:
        if started_tx and conn.in_transaction:
            conn.execute("ROLLBACK")


def _snapshot_search_backlog_tx(
    conn: sqlite3.Connection,
    *,
    max_rows: int,
    max_bytes: int,
) -> _SearchSnapshot | None:
    if not _has_session_events(conn):
        return None
    wm_row = conn.execute(
        "SELECT v FROM search_index_state WHERE k = 'session_events_rowid'"
    ).fetchone()
    watermark = int(wm_row[0]) if wm_row else 0
    marks = ",".join("?" for _ in _SEARCH_EVENT_TYPES)
    rows = conn.execute(
        "SELECT rowid, session_id, seq, turn, step, event_type, "
        "payload_json, occurred_at FROM session_events "
        f"WHERE rowid > ? AND event_type IN ({marks}) "
        "ORDER BY rowid ASC LIMIT ?",
        (watermark, *_SEARCH_EVENT_TYPES, max_rows),
    ).fetchall()
    if not rows:
        # No searchable events past the watermark: advance past trailing
        # framework/stream events so polling does not rescan them.
        tail = conn.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM session_events"
        ).fetchone()
        tail_rowid = int(tail[0] or 0)
        if tail_rowid <= watermark:
            return None
        return _SearchSnapshot(
            watermark=watermark,
            bounded=(),
            last_rowid=tail_rowid,
            tasks_by_sid={},
            accepted_by_sid={},
            prior_calls={},
        )
    bounded: list[tuple[Any, ...]] = []
    total_bytes = 0
    max_turns: dict[str, int] = {}
    for row in rows:
        item = tuple(row)
        bounded.append(item)
        total_bytes += len(str(item[6]))
        sid = str(item[1])
        max_turns[sid] = max(max_turns.get(sid, 0), int(item[3]))
        if total_bytes >= max_bytes:
            break
    sids = list(dict.fromkeys(str(item[1]) for item in bounded))
    tasks_by_sid = _load_session_tasks(conn, sids)
    prior_calls: dict[tuple[str, str], str] = {}
    for start in range(0, len(sids), 200):
        chunk = sids[start : start + 200]
        ph = ",".join("?" for _ in chunk)
        crows = conn.execute(
            f"SELECT session_id, payload_json FROM session_events "
            f"WHERE event_type = 'tool/call' AND session_id IN ({ph}) "
            f"ORDER BY rowid DESC LIMIT 2000",
            chunk,
        ).fetchall()
        for csid, cjson in crows:
            try:
                cp = json.loads(str(cjson))
            except ValueError:
                continue
            cid = str(cp.get("call_id") or "").strip()
            cname = str(cp.get("name") or "").strip()
            key = (str(csid), cid)
            if cid and cname and key not in prior_calls:
                prior_calls[key] = cname
    accepted_by_sid = {
        sid: _load_accepted_inputs(conn, sid, max_turns[sid])
        for sid, tasks in tasks_by_sid.items()
        if tasks
    }
    last_rowid = int(bounded[-1][0])
    if len(rows) < max_rows and total_bytes < max_bytes:
        # Short batch: advance past trailing non-searchable events too.
        tail = conn.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM session_events"
        ).fetchone()
        last_rowid = max(last_rowid, int(tail[0] or 0))
    return _SearchSnapshot(
        watermark=watermark,
        bounded=tuple(bounded),
        last_rowid=last_rowid,
        tasks_by_sid=tasks_by_sid,
        accepted_by_sid=accepted_by_sid,
        prior_calls=prior_calls,
    )


def _prepare_search_batch(
    snapshot: _SearchSnapshot,
) -> list[tuple[Any, ...]]:
    owners_by_sid = {
        sid: _resolve_turn_owners(
            snapshot.accepted_by_sid.get(sid, ()), tasks
        )
        for sid, tasks in snapshot.tasks_by_sid.items()
        if tasks
    }
    call_names: dict[tuple[str, str], str] = dict(snapshot.prior_calls)
    prepared: list[tuple[Any, ...]] = []
    for (
        rowid,
        sid_raw,
        seq,
        turn_raw,
        step,
        event_type,
        payload_json,
        occurred_at_raw,
    ) in snapshot.bounded:
        sid = str(sid_raw)
        tasks = snapshot.tasks_by_sid.get(sid)
        if not tasks:
            continue
        kind, raw_text = _extract_event_text(
            str(event_type), str(payload_json), call_names, sid
        )
        content, truncated = _prepare_doc_text(raw_text)
        if not content:
            continue
        turn = int(turn_raw)
        occurred_at = str(occurred_at_raw)
        owner = owners_by_sid.get(sid, {}).get(turn) or _fallback_owner(
            tasks, occurred_at
        )
        prepared.append(
            (
                int(rowid),
                owner.thread_key,
                owner.task_id,
                sid,
                owner.source,
                owner.specialist,
                kind,
                turn,
                int(step),
                int(seq),
                occurred_at,
                truncated,
                content,
            )
        )
    return prepared


def _load_prior_assistant_docs(
    tx: sqlite3.Connection,
    prepared: Sequence[tuple[Any, ...]],
) -> dict[tuple[str, int], str]:
    pairs = list(
        dict.fromkeys(
            (str(doc[3]), int(doc[7]))
            for doc in prepared
            if doc[6] == "final"
        )
    )
    prior_by_turn: dict[tuple[str, int], str] = {}
    for start in range(0, len(pairs), 200):
        chunk = pairs[start : start + 200]
        values_sql = ", ".join("(?, ?)" for _ in chunk)
        params = [value for pair in chunk for value in pair]
        rows = tx.execute(
            "SELECT session_id, turn, content FROM search_docs "
            "WHERE kind = 'assistant' "
            f"AND (session_id, turn) IN ({values_sql}) "
            "ORDER BY doc_id DESC",
            params,
        ).fetchall()
        for sid, turn, content in rows:
            prior_by_turn.setdefault((str(sid), int(turn)), str(content))
    return prior_by_turn


def _commit_search_batch(
    tx: sqlite3.Connection,
    snapshot: _SearchSnapshot,
    prepared: Sequence[tuple[Any, ...]],
    tx_budget_ms: float,
) -> bool:
    wm_row = tx.execute(
        "SELECT v FROM search_index_state WHERE k = 'session_events_rowid'"
    ).fetchone()
    current_wm = int(wm_row[0]) if wm_row else 0
    if current_wm != snapshot.watermark:
        return False
    deadline = time.monotonic() + tx_budget_ms / 1000.0
    interrupted = False

    def _budget_check() -> int:
        nonlocal interrupted
        if time.monotonic() > deadline:
            interrupted = True
            return 1
        return 0

    tx.set_progress_handler(_budget_check, 2000)
    try:
        if prepared:
            prior_by_turn = _load_prior_assistant_docs(tx, prepared)
            to_insert: list[tuple[Any, ...]] = []
            for doc in sorted(prepared, key=lambda d: int(d[0])):
                key = (str(doc[3]), int(doc[7]))
                if doc[6] == "assistant":
                    prior_by_turn[key] = str(doc[12])
                elif doc[6] == "final":
                    prior = prior_by_turn.get(key)
                    if (
                        prior is not None
                        and prior.strip() == str(doc[12]).strip()
                    ):
                        continue
                to_insert.append(doc)
            if to_insert:
                tkeys = list(
                    {str(d[1]) for d in to_insert if str(d[1])}
                )
                purged: set[str] = set()
                for start in range(0, len(tkeys), 200):
                    chunk = tkeys[start : start + 200]
                    ph = ",".join("?" for _ in chunk)
                    prows = tx.execute(
                        f"SELECT thread_key FROM threads "
                        f"WHERE purged_at IS NOT NULL "
                        f"AND thread_key IN ({ph})",
                        chunk,
                    ).fetchall()
                    purged.update(str(r[0]) for r in prows)
                if purged:
                    to_insert = [
                        d for d in to_insert if str(d[1]) not in purged
                    ]
            if to_insert:
                tx.executemany(
                    "INSERT OR IGNORE INTO search_docs("
                    "source_rowid, thread_key, task_id, session_id, "
                    "source, specialist, kind, turn, step, event_seq, "
                    "occurred_at, truncated, content"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    to_insert,
                )
        tx.execute(
            "INSERT OR REPLACE INTO search_index_state(k, v) "
            "VALUES ('session_events_rowid', ?)",
            (snapshot.last_rowid,),
        )
    except sqlite3.OperationalError as exc:
        if interrupted or "interrupted" in str(exc).lower():
            raise _SearchTxBudgetExceeded(str(exc)) from exc
        raise
    finally:
        tx.set_progress_handler(None, 0)
    return True


class _SearchTxBudgetExceeded(sqlite3.OperationalError):
    """Own progress handler aborted the batch before commit."""


_TX_BUDGET_MAX_RETRIES = 16


async def _index_one_search_batch(
    ledger: NikaLedger,
    *,
    max_rows: int,
    max_bytes: int,
    tx_budget_ms: float,
) -> tuple[int, bool]:
    """Run one snapshot/prepare/commit attempt. Returns (size, committed)."""

    def _read_snapshot() -> _SearchSnapshot | None:
        with ledger._lock:
            return _snapshot_search_backlog(
                ledger._conn,
                max_rows=max_rows,
                max_bytes=max_bytes,
            )

    snapshot = await ledger._submit(_read_snapshot)
    if snapshot is None:
        return 0, False
    prepared = (
        await asyncio.to_thread(_prepare_search_batch, snapshot)
        if snapshot.bounded
        else []
    )

    def _write() -> bool:
        with ledger._write_tx() as tx:
            return _commit_search_batch(
                tx, snapshot, prepared, tx_budget_ms
            )

    committed = await ledger._submit(_write)
    return len(snapshot.bounded), committed


async def index_search_backlog(
    ledger: NikaLedger,
    *,
    max_rows: int = 100,
    max_bytes: int = 300_000,
    tx_budget_ms: float = 30.0,
) -> int:
    """Snapshot on ledger thread, clean off-loop, commit in a short write tx.

    Returns 0 only when the backlog is empty or a concurrent worker advanced
    the watermark. Budget interruptions shrink the batch and retry; if even a
    single row cannot commit, raise instead of reporting a false empty state.
    """
    batch_rows = max_rows
    batch_bytes = max_bytes
    for attempt in range(1, _TX_BUDGET_MAX_RETRIES + 1):
        attempt_budget = (
            max(tx_budget_ms * 4, 250.0)
            if batch_rows <= 1 and attempt == _TX_BUDGET_MAX_RETRIES
            else tx_budget_ms
        )
        try:
            size, committed = await _index_one_search_batch(
                ledger,
                max_rows=batch_rows,
                max_bytes=batch_bytes,
                tx_budget_ms=attempt_budget,
            )
        except _SearchTxBudgetExceeded as exc:
            if batch_rows <= 1 and attempt >= _TX_BUDGET_MAX_RETRIES:
                raise sqlite3.OperationalError(
                    "Search index batch deferred: interrupted under budget"
                ) from exc
            # Yield briefly so a transient OS/IO stall does not cascade-halve
            # all the way to 1 row before the next commit attempt.
            await asyncio.sleep(min(0.005 * attempt, 0.05))
            if batch_rows > 1:
                batch_rows = max(1, batch_rows // 2)
                batch_bytes = max(1024, batch_bytes // 2)
                logger.info(
                    "Search index tx budget %.1fms exceeded; retrying with "
                    "max_rows=%d",
                    tx_budget_ms,
                    batch_rows,
                )
            continue
        except sqlite3.OperationalError as exc:
            logger.warning("Search index batch deferred: %s", exc)
            raise
        return size if committed else 0
    raise sqlite3.OperationalError(
        "Search index batch deferred: budget retries exhausted"
    )


def _escape_like(text: str) -> str:
    return (
        text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )


def _build_snippet(
    content: str, query: str, match_case: bool
) -> tuple[str, int, int]:
    flags = 0 if match_case else re.IGNORECASE
    hit = re.search(re.escape(query), content, flags)
    pos = hit.start() if hit is not None else 0
    q_len = len(query)
    before = min(pos, max(24, (_SNIPPET_BUDGET - q_len) // 2))
    start = pos - before
    end = min(len(content), start + max(_SNIPPET_BUDGET, q_len + 24))
    if end - start > 238:
        end = start + 238
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    snippet = redact_secrets(
        clean_search_text(prefix + content[start:end] + suffix)
    )[:240]
    snip_hit = re.search(re.escape(query), snippet, flags)
    if snip_hit is None:
        return snippet, 0, 0
    # Frontend slices strings by UTF-16 code units, not Python code points.
    hl_start = len(snippet[: snip_hit.start()].encode("utf-16-le")) // 2
    hl_end = len(snippet[: snip_hit.end()].encode("utf-16-le")) // 2
    return snippet, hl_start, hl_end


def _source_filter(source: str | None, alias: str) -> tuple[str, list[Any]]:
    if not source or not source.strip():
        return "", []
    normalized = normalize_source(source)
    if normalized == "feishu":
        return (
            f" AND ({alias}.source = 'feishu' OR "
            f"{alias}.source LIKE 'feishu\\_%' ESCAPE '\\')",
            [],
        )
    return f" AND {alias}.source = ?", [normalized]


def query_search_docs(
    conn: sqlite3.Connection,
    query: str,
    *,
    thread_key: str | None = None,
    specialist: str | None = None,
    source: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    until: str | None = None,
    match_case: bool = False,
    before_doc_id: int | None = None,
    limit: int = 50,
    budget_ms: float = 150.0,
    include_archived: bool = True,
    extra_filter: tuple[str, list[Any]] | None = None,
) -> tuple[list[SearchHit], bool, str]:
    """Run bounded literal substring search on a read connection."""
    q = clean_query(query)
    if not q:
        return [], False, ""
    cap = 500 if thread_key else 50
    lim = max(1, min(int(limit), cap))
    filters = ""
    params: list[Any] = []
    if specialist:
        filters += " AND d.specialist = ?"
        params.append(specialist)
    if kind and kind in SEARCH_KINDS:
        filters += " AND d.kind = ?"
        params.append(kind)
    if since:
        filters += " AND d.occurred_at >= ?"
        params.append(since)
    if until:
        filters += " AND d.occurred_at <= ?"
        params.append(until)
    if before_doc_id is not None and before_doc_id > 0:
        filters += " AND d.doc_id < ?"
        params.append(before_doc_id)
    src_sql, src_params = _source_filter(source, "d")
    filters += src_sql
    params.extend(src_params)
    if not include_archived:
        filters += (
            " AND NOT EXISTS (SELECT 1 FROM threads t "
            "WHERE t.thread_key = d.thread_key "
            "AND (t.archived_at IS NOT NULL OR t.purged_at IS NOT NULL))"
        )
    if extra_filter is not None:
        filters += f" AND ({extra_filter[0]})"
        params.extend(extra_filter[1])

    if thread_key and len(q) >= 3:
        # Trigram MATCH is case-insensitive; for match_case add instr() as an
        # exact post-filter so case-sensitive search stays O(hits), not O(N).
        fts_q = '"' + q.replace('"', '""') + '"'
        case_sql = " AND instr(d.content, ?) > 0" if match_case else ""
        sql = (
            "SELECT d.* FROM search_fts f "
            "JOIN search_docs d ON d.doc_id = f.rowid "
            "WHERE search_fts MATCH ? AND d.thread_key = ?"
            f"{case_sql}{filters} "
            "ORDER BY d.doc_id ASC LIMIT ?"
        )
        sql_params = (
            [fts_q, thread_key, q, *params, lim + 1]
            if match_case
            else [fts_q, thread_key, *params, lim + 1]
        )
    elif thread_key:
        match_sql = (
            "instr(d.content, ?) > 0"
            if match_case
            else "d.content LIKE ? ESCAPE '\\'"
        )
        needle = q if match_case else f"%{_escape_like(q)}%"
        sql = (
            "SELECT d.* FROM search_docs d WHERE d.thread_key = ? "
            f"AND {match_sql}{filters} "
            "ORDER BY d.doc_id ASC LIMIT ?"
        )
        sql_params = [thread_key, needle, *params, lim + 1]
    elif len(q) >= 3:
        fts_q = '"' + q.replace('"', '""') + '"'
        case_sql = " AND instr(d.content, ?) > 0" if match_case else ""
        sql = (
            "SELECT d.* FROM search_fts f "
            "JOIN search_docs d ON d.doc_id = f.rowid "
            f"WHERE search_fts MATCH ?{case_sql}{filters} "
            "ORDER BY f.rowid DESC LIMIT ?"
        )
        sql_params = (
            [fts_q, q, *params, lim + 1]
            if match_case
            else [fts_q, *params, lim + 1]
        )
    else:
        match_sql = (
            "instr(d.content, ?) > 0"
            if match_case
            else "d.content LIKE ? ESCAPE '\\'"
        )
        needle = q if match_case else f"%{_escape_like(q)}%"
        sql = (
            f"SELECT d.* FROM search_docs d WHERE {match_sql}{filters} "
            "ORDER BY d.doc_id DESC LIMIT ?"
        )
        sql_params = [needle, *params, lim + 1]

    deadline = time.monotonic() + budget_ms / 1000.0

    def _budget_check() -> int:
        return 1 if time.monotonic() > deadline else 0

    rows: list[sqlite3.Row] = []
    partial = False
    reason = ""
    conn.set_progress_handler(_budget_check, 2000)
    try:
        cur = conn.execute(sql, sql_params)
        try:
            for row in cur:
                rows.append(row)
        finally:
            cur.close()
    except sqlite3.OperationalError as exc:
        if "interrupt" not in str(exc).lower():
            raise
        partial = True
        reason = "timeout"
    finally:
        conn.set_progress_handler(None, 0)
    if len(rows) > lim:
        rows = rows[:lim]
        partial = True
        reason = "limit"
    hits = [
        SearchHit(
            doc_id=int(r["doc_id"]),
            thread_key=str(r["thread_key"]),
            task_id=str(r["task_id"]),
            session_id=str(r["session_id"]),
            specialist=str(r["specialist"]),
            kind=str(r["kind"]),
            turn=int(r["turn"]),
            step=int(r["step"]),
            event_seq=int(r["event_seq"]),
            occurred_at=str(r["occurred_at"]),
            truncated=bool(r["truncated"]),
            snippet=snip,
            hl_start=hl_s,
            hl_end=hl_e,
            source=str(r["source"]),
        )
        for r in rows
        for snip, hl_s, hl_e in (
            _build_snippet(str(r["content"]), q, match_case),
        )
    ]
    return hits, partial, reason
