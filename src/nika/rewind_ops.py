"""Turn-level file checkpoints and in-place code/chat rewind."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import new_id, utc_now

from .db import NikaLedger
from .fork_ops import (
    DbTarget,
    ForkBoundaryError,
    ForkNotFoundError,
    _connect,
    _is_top_level_turn,
    _max_output_seq,
    _select_kept_tasks,
    _select_session_prefix,
)

_REWIND_MODES = frozenset({"code", "chat", "both"})
_ROLLBACK = "ROLLBACK"


class RewindError(Exception):
    """Base error for checkpoint listing and rewind operations."""


class RewindNotFoundError(RewindError):
    """Thread, task, or checkpoint anchor does not exist."""


class RewindBusyError(RewindError):
    """Thread currently has an active turn and cannot be rewound."""


class RewindBoundaryError(RewindError):
    """Anchor cannot be aligned to a clean conversation boundary."""


class RewindValidationError(RewindError):
    """Invalid rewind mode or arguments."""


@dataclass(frozen=True)
class CheckpointAnchor:
    """One rewindable turn anchor shown in `/rewind` or the HTTP API."""

    task_id: str
    created_at: str
    prompt: str
    file_count: int
    kind: str = "turn"


@dataclass(frozen=True)
class RewindResult:
    """Outcome of restoring files and/or truncating conversation history."""

    thread_key: str
    anchor_task_id: str
    mode: str
    restored: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    removed_tasks: int = 0
    backup_id: str = ""


@dataclass(frozen=True)
class _ChatCut:
    removed_task_ids: tuple[str, ...]
    tasks_json: str
    outputs_json: str
    session_cuts: Mapping[str, tuple[int, str]]
    q_cut: int
    last_task_id: str | None
    last_session_id: str | None
    last_specialist: str | None


def _sha(data: bytes | None) -> str:
    return hashlib.sha256(data).hexdigest() if data is not None else ""


def _db_target(ledger: NikaLedger) -> DbTarget:
    return ledger._conn if str(ledger.path) == ":memory:" else ledger.path


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


async def list_checkpoints(
    ledger: NikaLedger, thread_key: str, *, limit: int = 20
) -> list[CheckpointAnchor]:
    """Return recent rewind anchors for a thread, newest first."""
    rows = await ledger.list_thread_checkpoints(thread_key, limit=limit)
    return [
        CheckpointAnchor(
            task_id=str(r["task_id"]),
            created_at=str(r["created_at"]),
            prompt=str(r["prompt"]),
            file_count=int(r["file_count"]),
            kind=str(r["kind"]),
        )
        for r in rows
    ]


def _anchor_row(
    conn: sqlite3.Connection, thread_key: str, anchor_task_id: str
) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT seq, checkpoint_id, task_id FROM file_checkpoints "
        "WHERE thread_key = ? AND task_id = ? ORDER BY rowid DESC LIMIT 1",
        (thread_key, anchor_task_id),
    ).fetchone()
    if row is None:
        raise RewindNotFoundError("checkpoint_not_found")
    return row


def _load_code_replay(
    target: DbTarget, *, thread_key: str, anchor_task_id: str
) -> tuple[
    list[tuple[str, str, str]],
    dict[str, bytes],
    dict[str, bytes | None],
]:
    with _connect(target, readonly=True) as conn:
        anchor = _anchor_row(conn, thread_key, anchor_task_id)
        rows = conn.execute(
            "SELECT e.path, e.before_hash, e.after_hash "
            "FROM file_checkpoints c "
            "JOIN checkpoint_entries e ON e.checkpoint_id = c.checkpoint_id "
            "WHERE c.thread_key = ? AND c.rowid > ? "
            "ORDER BY c.rowid DESC, e.rowid ASC",
            (thread_key, int(anchor["seq"])),
        ).fetchall()
        steps = [
            (str(r["path"]), str(r["before_hash"]), str(r["after_hash"]))
            for r in rows
        ]
        hashes = sorted({h for _, h, _ in steps if h})
        blobs: dict[str, bytes] = {}
        for sha in hashes:
            blob = conn.execute(
                "SELECT data FROM checkpoint_blobs WHERE sha256 = ?", (sha,)
            ).fetchone()
            if blob is not None:
                blobs[sha] = bytes(blob["data"])
    current: dict[str, bytes | None] = {}
    for raw_path, _, _ in steps:
        if raw_path not in current:
            p = Path(raw_path)
            current[raw_path] = p.read_bytes() if p.is_file() else None
    return steps, blobs, current


def _replay_code(
    steps: Sequence[tuple[str, str, str]], blobs: Mapping[str, bytes]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    restored: list[str] = []
    conflicts: list[str] = []
    conflicted: set[str] = set()
    for raw_path, before_hash, after_hash in steps:
        if raw_path in conflicted:
            continue
        target_bytes = blobs.get(before_hash) if before_hash else None
        p = Path(raw_path)
        current = p.read_bytes() if p.is_file() else None
        if current == target_bytes:
            continue
        if _sha(current) != after_hash:
            conflicted.add(raw_path)
            conflicts.append(raw_path)
            continue
        if target_bytes is None:
            p.unlink(missing_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(target_bytes)
        if raw_path not in restored:
            restored.append(raw_path)
    return tuple(restored), tuple(conflicts)


def _record_code_backup(
    target: DbTarget,
    *,
    thread_key: str,
    anchor_task_id: str,
    backup_id: str,
    current: Mapping[str, bytes | None],
) -> None:
    with _connect(target, readonly=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            tip = conn.execute(
                "SELECT task_id FROM tasks WHERE thread_key = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (thread_key,),
            ).fetchone()
            tip_tid = str(tip["task_id"]) if tip is not None else anchor_task_id
            conn.execute(
                "INSERT OR REPLACE INTO file_checkpoints("
                "checkpoint_id, thread_key, task_id, kind, prompt, "
                "file_count, created_at) "
                "VALUES (?, ?, ?, 'backup', ?, ?, ?)",
                (
                    f"cp_{backup_id}",
                    thread_key,
                    tip_tid,
                    f"backup before rewind to {anchor_task_id}",
                    len(current),
                    utc_now(),
                ),
            )
            for raw_path, data in current.items():
                sha = _sha(data)
                if data is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO checkpoint_blobs(sha256, data) "
                        "VALUES (?, ?)",
                        (sha, data),
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO checkpoint_entries("
                    "checkpoint_id, path, before_hash, after_hash"
                    ") VALUES (?, ?, ?, ?)",
                    (f"cp_{backup_id}", raw_path, sha, sha),
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute(_ROLLBACK)
            raise


def _root_anchor(
    tasks: Sequence[sqlite3.Row], anchor_task_id: str
) -> sqlite3.Row:
    by_id = {str(t["task_id"]): t for t in tasks}
    cur = by_id.get(anchor_task_id)
    if cur is None:
        raise RewindNotFoundError("task_not_found")
    seen: set[str] = set()
    while cur["parent_task_id"] is not None:
        pid = str(cur["parent_task_id"])
        if pid in seen or pid not in by_id:
            break
        seen.add(pid)
        cur = by_id[pid]
    return cur


def _json_rows(rows: Sequence[sqlite3.Row]) -> str:
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item.pop("rowid", None)
        out.append(item)
    return json.dumps(out, ensure_ascii=False, default=str)


def _prepare_chat_cut(
    target: DbTarget, *, thread_key: str, anchor_task_id: str
) -> _ChatCut:
    try:
        return _prepare_chat_cut_locked(
            target, thread_key=thread_key, anchor_task_id=anchor_task_id
        )
    except ForkNotFoundError as exc:
        raise RewindNotFoundError(str(exc)) from exc
    except ForkBoundaryError as exc:
        raise RewindBoundaryError(str(exc)) from exc


def _session_cuts(
    conn: sqlite3.Connection,
    tasks: Sequence[sqlite3.Row],
    kept: Sequence[sqlite3.Row],
    anchor: sqlite3.Row,
) -> dict[str, tuple[int, str]]:
    cuts: dict[str, tuple[int, str]] = {}
    if not _has_table(conn, "session_events"):
        return {str(t["session_id"]): (0, "[]") for t in tasks}
    for sid in dict.fromkeys(str(t["session_id"]) for t in tasks):
        srows = conn.execute(
            "SELECT rowid, * FROM session_events "
            "WHERE session_id = ? ORDER BY seq ASC",
            (sid,),
        ).fetchall()
        sid_kept = [t for t in kept if str(t["session_id"]) == sid]
        prefix, _ = _select_session_prefix(
            srows,
            sid_kept,
            is_anchor_session=(sid == str(anchor["session_id"])),
            max_occurred_at=str(anchor["updated_at"]),
        )
        cutoff = int(prefix[-1]["seq"]) if prefix else 0
        tail = [r for r in srows if int(r["seq"]) > cutoff]
        cuts[sid] = (cutoff, _json_rows(tail))
    return cuts


def _require_idle_thread(conn: sqlite3.Connection, thread_key: str) -> None:
    th = conn.execute(
        "SELECT active_task_id, purged_at FROM threads WHERE thread_key = ?",
        (thread_key,),
    ).fetchone()
    if th is None or th["purged_at"] is not None:
        raise RewindNotFoundError("thread_not_found")
    if th["active_task_id"] is not None:
        raise RewindBusyError("thread_busy")


def _prepare_chat_cut_locked(
    target: DbTarget, *, thread_key: str, anchor_task_id: str
) -> _ChatCut:
    with _connect(target, readonly=True) as conn:
        owns_tx = not conn.in_transaction
        if owns_tx:
            conn.execute("BEGIN")
        try:
            _require_idle_thread(conn, thread_key)
            tasks = conn.execute(
                "SELECT rowid, * FROM tasks WHERE thread_key = ? "
                "ORDER BY rowid ASC",
                (thread_key,),
            ).fetchall()
            anchor = _root_anchor(tasks, anchor_task_id)
            kept, q_anchor = _select_kept_tasks(
                conn,
                thread_key,
                tasks,
                anchor,
                explicit_anchor=True,
                exclude_anchor=False,
            )
            kept_ids = {str(t["task_id"]) for t in kept}
            if str(anchor["task_id"]) not in kept_ids:
                raise RewindBoundaryError("anchor_outside_cutoff")
            removed = [t for t in tasks if str(t["task_id"]) not in kept_ids]
            q_cut = (
                q_anchor
                if q_anchor is not None
                else _max_output_seq(conn, thread_key, kept)
            )
            out_tail = conn.execute(
                "SELECT rowid, * FROM output_events WHERE thread_key = ? "
                "AND seq > ? AND kind != 'title_updated' ORDER BY seq ASC",
                (thread_key, q_cut),
            ).fetchall()
            top_kept = [t for t in kept if _is_top_level_turn(t)]
            last = top_kept[-1] if top_kept else None
            return _ChatCut(
                removed_task_ids=tuple(str(t["task_id"]) for t in removed),
                tasks_json=_json_rows(removed),
                outputs_json=_json_rows(out_tail),
                session_cuts=_session_cuts(conn, tasks, kept, anchor),
                q_cut=q_cut,
                last_task_id=str(last["task_id"]) if last is not None else None,
                last_session_id=(
                    str(last["session_id"]) if last is not None else None
                ),
                last_specialist=(
                    str(last["specialist"]) if last is not None else None
                ),
            )
        finally:
            if owns_tx and conn.in_transaction:
                conn.execute(_ROLLBACK)


def _delete_removed_tasks(
    conn: sqlite3.Connection, thread_key: str, cut: _ChatCut
) -> None:
    ids = list(cut.removed_task_ids)
    if ids:
        marks = ",".join("?" for _ in ids)
        conn.execute(
            f"DELETE FROM search_docs WHERE task_id IN ({marks})", ids
        )
        conn.execute(
            f"DELETE FROM ingress_events WHERE thread_key = ? "
            f"AND task_id IN ({marks})",
            (thread_key, *ids),
        )
        conn.execute(
            f"UPDATE delivery_outbox SET status = 'superseded', "
            f"updated_at = ? WHERE thread_key = ? AND status = 'pending' "
            f"AND task_id IN ({marks})",
            (utc_now(), thread_key, *ids),
        )
        conn.execute(
            f"DELETE FROM tasks WHERE thread_key = ? AND task_id IN ({marks})",
            (thread_key, *ids),
        )
    conn.execute(
        "DELETE FROM output_events WHERE thread_key = ? AND seq > ? "
        "AND kind != 'title_updated'",
        (thread_key, cut.q_cut),
    )
    has_meta = _has_table(conn, "session_meta")
    for sid, (cutoff, _) in cut.session_cuts.items():
        conn.execute(
            "DELETE FROM search_docs WHERE session_id = ? AND event_seq > ?",
            (sid, cutoff),
        )
        conn.execute(
            "DELETE FROM session_events WHERE session_id = ? AND seq > ?",
            (sid, cutoff),
        )
        if has_meta:
            conn.execute(
                "DELETE FROM session_meta WHERE session_id = ?", (sid,)
            )


def _commit_chat_cut(
    target: DbTarget,
    *,
    thread_key: str,
    anchor_task_id: str,
    backup_id: str,
    cut: _ChatCut,
) -> None:
    snapshot = json.dumps(
        {
            "tasks": json.loads(cut.tasks_json),
            "output_events": json.loads(cut.outputs_json),
            "session_events": {
                sid: json.loads(tail)
                for sid, (_, tail) in cut.session_cuts.items()
            },
        },
        ensure_ascii=False,
    )
    with _connect(target, readonly=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            th = conn.execute(
                "SELECT active_task_id FROM threads WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
            if th is None or th["active_task_id"] is not None:
                raise RewindBusyError("thread_busy")
            conn.execute(
                "INSERT INTO rewind_backups("
                "backup_id, thread_key, anchor_task_id, snapshot_json, "
                "created_at) VALUES (?, ?, ?, ?, ?)",
                (backup_id, thread_key, anchor_task_id, snapshot, utc_now()),
            )
            _delete_removed_tasks(conn, thread_key, cut)
            conn.execute(
                "UPDATE threads SET last_task_id = ?, last_session_id = ?, "
                "last_specialist = COALESCE(?, last_specialist), "
                "last_output_seq = COALESCE((SELECT MAX(seq) "
                "FROM output_events WHERE thread_key = ?), 0), "
                "updated_at = ? WHERE thread_key = ?",
                (
                    cut.last_task_id,
                    cut.last_session_id,
                    cut.last_specialist,
                    thread_key,
                    utc_now(),
                    thread_key,
                ),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute(_ROLLBACK)
            raise


async def _ensure_thread_idle(ledger: NikaLedger, thread_key: str) -> None:
    th = await ledger.get_thread(thread_key)
    if th is None:
        raise RewindNotFoundError("thread_not_found")
    if th.active_task_id is not None:
        raise RewindBusyError("thread_busy")


async def rewind(
    ledger: NikaLedger,
    store: Any | None,
    *,
    thread_key: str,
    anchor_task_id: str,
    mode: str = "both",
) -> RewindResult:
    """Restore files and/or truncate chat history back to a checkpoint anchor."""
    cleaned_mode = mode.strip().lower() or "both"
    cleaned_anchor = anchor_task_id.strip()
    if cleaned_mode not in _REWIND_MODES:
        raise RewindValidationError(f"invalid_rewind_mode:{mode}")
    if not cleaned_anchor:
        raise RewindValidationError("anchor_task_id_required")
    del store
    target = _db_target(ledger)
    restored: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    removed_count = 0
    backup_id = new_id("bk")
    if cleaned_mode in ("chat", "both"):
        await _ensure_thread_idle(ledger, thread_key)
    if cleaned_mode in ("code", "both"):
        steps, blobs, current = await asyncio.to_thread(
            _load_code_replay,
            target,
            thread_key=thread_key,
            anchor_task_id=cleaned_anchor,
        )
        await asyncio.to_thread(
            _record_code_backup,
            target,
            thread_key=thread_key,
            anchor_task_id=cleaned_anchor,
            backup_id=backup_id,
            current=current,
        )
        restored, conflicts = await asyncio.to_thread(
            _replay_code, steps, blobs
        )
    if cleaned_mode in ("chat", "both"):
        cut = await asyncio.to_thread(
            _prepare_chat_cut,
            target,
            thread_key=thread_key,
            anchor_task_id=cleaned_anchor,
        )
        removed_count = len(cut.removed_task_ids)
        await asyncio.to_thread(
            _commit_chat_cut,
            target,
            thread_key=thread_key,
            anchor_task_id=cleaned_anchor,
            backup_id=backup_id,
            cut=cut,
        )
    return RewindResult(
        thread_key=thread_key,
        anchor_task_id=cleaned_anchor,
        mode=cleaned_mode,
        restored=restored,
        conflicts=conflicts,
        removed_tasks=removed_count,
        backup_id=backup_id,
    )


def format_checkpoint_list(anchors: Sequence[CheckpointAnchor]) -> str:
    """Render `/rewind` anchor list for Feishu and Web chat."""
    if not anchors:
        return "当前话题暂无可回退锚点。"
    lines = ["可回退锚点（新→旧）："]
    for idx, a in enumerate(anchors, start=1):
        tag = "（备份）" if a.kind == "backup" else ""
        lines.append(
            f"{idx}. {a.created_at[:19]} {a.prompt or '(无摘要)'}"
            f"{tag} · 改动 {a.file_count} 文件"
        )
    lines.append("用法：/rewind <序号|task_id> [code|chat|both]")
    return "\n".join(lines)


def format_rewind_result(result: RewindResult) -> str:
    """Render `/rewind` execution summary."""
    parts = [f"已回退到锚点 {result.anchor_task_id}（mode={result.mode}）"]
    if result.mode in ("code", "both"):
        parts.append(f"还原文件 {len(result.restored)} 个")
        if result.conflicts:
            names = ", ".join(result.conflicts[:5])
            parts.append(f"⚠️ 冲突已跳过（外部已修改，未覆盖）：{names}")
    if result.mode in ("chat", "both"):
        parts.append(f"移除后续对话任务 {result.removed_tasks} 个")
    parts.append(f"备份锚点：{result.backup_id}")
    return "；".join(parts)


def _resolve_anchor_ref(anchors: Sequence[CheckpointAnchor], ref: str) -> str:
    if not ref.isdigit():
        return ref
    idx = int(ref)
    if idx < 1 or idx > len(anchors):
        raise RewindValidationError(f"序号超出范围（当前共 {len(anchors)} 个锚点）")
    return anchors[idx - 1].task_id


async def handle_rewind_command(
    text: str, *, ledger: NikaLedger, thread_key: str, store: Any | None = None
) -> str:
    """Parse `/rewind` or `/rewind <n|task_id> [code|chat|both]`."""
    tokens = text.strip().split()
    if len(tokens) == 1:
        return format_checkpoint_list(
            await list_checkpoints(ledger, thread_key)
        )
    usage = "用法：/rewind <序号|task_id> [code|chat|both]"
    mode = tokens[2] if len(tokens) == 3 else "both"
    if len(tokens) > 3 or mode not in _REWIND_MODES:
        return usage
    try:
        anchors = await list_checkpoints(ledger, thread_key)
        anchor = _resolve_anchor_ref(anchors, tokens[1])
        result = await rewind(
            ledger,
            store,
            thread_key=thread_key,
            anchor_task_id=anchor,
            mode=mode,
        )
    except RewindBusyError:
        return "当前话题正在运行中，请先 /stop 再执行 /rewind。"
    except RewindNotFoundError:
        return f"未找到锚点：{tokens[1]}"
    except RewindError as exc:
        return f"回退失败：{exc}"
    return format_rewind_result(result)
