"""Turn-level file checkpoints and atomic code/chat rewind with undo."""

from __future__ import annotations

import asyncio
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
from .history_view import HISTORY_CACHE
from .plan_mode import invalidate_plan_cache
from .rewind_restore import (
    RewindBackup,
    RewindBackupError,
    list_rewind_backups,
    load_backup_row,
    plan_file_restore,
    prune_rewind_backups,
    refresh_session_meta,
    restore_chat_snapshot,
)
from .watch_guard import invalidate_watch_cache
from .write_journal import _digest as _sha

_REWIND_MODES = frozenset({"code", "chat", "both"})
_BUSY_MESSAGE = "当前有正在运行或排队的任务，请先取消或等完成后再回退"


class RewindError(Exception):
    """Base error for checkpoint listing and rewind operations."""


class RewindNotFoundError(RewindError):
    """Thread, task, checkpoint, or backup anchor does not exist."""


class RewindBusyError(RewindError):
    """Thread has running/queued tasks and cannot be rewound."""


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
    ingress_json: str
    outputs_json: str
    session_cuts: Mapping[str, tuple[int, str]]
    q_cut: int
    last_task_id: str | None
    last_session_id: str | None
    last_specialist: str | None
    thread_before: dict[str, Any]


@dataclass(frozen=True)
class _RewindPlan:
    mode: str
    cut: _ChatCut | None
    file_plan: dict[str, bytes | None]
    pre_images: dict[str, bytes | None]
    conflicts: tuple[str, ...]
    thread_before: dict[str, Any]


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


def _require_thread_quiet(conn: sqlite3.Connection, thread_key: str) -> None:
    """Reject rewind if the thread or any specialist child task is active."""
    th = conn.execute(
        "SELECT active_task_id, purged_at FROM threads WHERE thread_key = ?",
        (thread_key,),
    ).fetchone()
    if th is None or th["purged_at"] is not None:
        raise RewindNotFoundError("thread_not_found")
    if th["active_task_id"] is not None:
        raise RewindBusyError(_BUSY_MESSAGE)
    busy = conn.execute(
        "SELECT 1 FROM tasks WHERE thread_key = ? "
        "AND status IN ('queued', 'running') LIMIT 1",
        (thread_key,),
    ).fetchone()
    if busy is not None:
        raise RewindBusyError(_BUSY_MESSAGE)


async def list_checkpoints(
    ledger: NikaLedger, thread_key: str, *, limit: int = 20
) -> list[CheckpointAnchor]:
    """Return recent turn anchors for a thread, newest first."""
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
        if str(r["kind"]) == "turn"
    ]


def _anchor_row(
    conn: sqlite3.Connection, thread_key: str, anchor_task_id: str
) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT seq, checkpoint_id, task_id FROM file_checkpoints "
        "WHERE thread_key = ? AND task_id = ? AND kind = 'turn' "
        "ORDER BY seq DESC LIMIT 1",
        (thread_key, anchor_task_id),
    ).fetchone()
    if row is None:
        raise RewindNotFoundError("checkpoint_not_found")
    return row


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


def _rows_as_dicts(rows: Sequence[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


def _session_cuts(
    conn: sqlite3.Connection,
    tasks: Sequence[sqlite3.Row],
    kept: Sequence[sqlite3.Row],
    anchor: sqlite3.Row,
) -> dict[str, tuple[int, str]]:
    if not _has_table(conn, "session_events"):
        return {str(t["session_id"]): (0, "[]") for t in tasks}
    cuts: dict[str, tuple[int, str]] = {}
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
        cuts[sid] = (cutoff, json.dumps(_rows_as_dicts(tail), default=str))
    return cuts


def _prepare_chat_cut_conn(
    conn: sqlite3.Connection, thread_key: str, anchor_task_id: str
) -> _ChatCut:
    try:
        return _prepare_chat_cut_inner(conn, thread_key, anchor_task_id)
    except ForkNotFoundError as exc:
        raise RewindNotFoundError(str(exc)) from exc
    except ForkBoundaryError as exc:
        raise RewindBoundaryError(str(exc)) from exc


def _prepare_chat_cut_inner(
    conn: sqlite3.Connection, thread_key: str, anchor_task_id: str
) -> _ChatCut:
    tasks = conn.execute(
        "SELECT rowid, * FROM tasks WHERE thread_key = ? ORDER BY rowid ASC",
        (thread_key,),
    ).fetchall()
    anchor = _root_anchor(tasks, anchor_task_id)
    kept, q_anchor = _select_kept_tasks(
        conn, thread_key, tasks, anchor, explicit_anchor=True
    )
    kept_ids = {str(t["task_id"]) for t in kept}
    if str(anchor["task_id"]) not in kept_ids:
        raise RewindBoundaryError("anchor_outside_cutoff")
    removed = [t for t in tasks if str(t["task_id"]) not in kept_ids]
    removed_ids = [str(t["task_id"]) for t in removed]
    ingress: list[sqlite3.Row] = []
    if removed_ids:
        marks = ",".join("?" for _ in removed_ids)
        ingress = conn.execute(
            f"SELECT * FROM ingress_events WHERE thread_key = ? "
            f"AND task_id IN ({marks})",
            (thread_key, *removed_ids),
        ).fetchall()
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
        removed_task_ids=tuple(removed_ids),
        tasks_json=json.dumps(_rows_as_dicts(removed), default=str),
        ingress_json=json.dumps(_rows_as_dicts(ingress), default=str),
        outputs_json=json.dumps(_rows_as_dicts(out_tail), default=str),
        session_cuts=_session_cuts(conn, tasks, kept, anchor),
        q_cut=q_cut,
        last_task_id=str(last["task_id"]) if last is not None else None,
        last_session_id=str(last["session_id"]) if last is not None else None,
        last_specialist=str(last["specialist"]) if last is not None else None,
        thread_before={},
    )


def _plan_code_replay(
    steps: Sequence[tuple[str, str, str]], blobs: Mapping[str, bytes]
) -> tuple[dict[str, bytes | None], dict[str, bytes | None], tuple[str, ...]]:
    """Simulate reverse replay in memory; touch zero files on conflict check."""
    sim_hash: dict[str, str] = {}
    pre_images: dict[str, bytes | None] = {}
    planned: dict[str, bytes | None] = {}
    conflicted: set[str] = set()

    def _current(raw_path: str) -> bytes | None:
        if raw_path not in pre_images:
            p = Path(raw_path)
            data = p.read_bytes() if p.is_file() else None
            pre_images[raw_path] = data
            sim_hash[raw_path] = _sha(data)
        return pre_images[raw_path]

    for raw_path, before_hash, after_hash in steps:
        if raw_path in conflicted:
            continue
        cur = _current(raw_path)
        if before_hash and before_hash not in blobs:
            raise RewindError(
                f"checkpoint blob missing for '{raw_path}' "
                f"(sha256={before_hash[:12]})"
            )
        target = blobs.get(before_hash) if before_hash else None
        if sim_hash[raw_path] == _sha(target):
            continue
        if sim_hash[raw_path] != after_hash:
            conflicted.add(raw_path)
            continue
        sim_hash[raw_path] = _sha(target)
        if cur != target:
            planned[raw_path] = target
    return (
        planned,
        {p: pre_images[p] for p in planned},
        tuple(p for p, _, _ in steps if p in conflicted),
    )


def _load_code_steps(
    conn: sqlite3.Connection, thread_key: str, anchor: sqlite3.Row
) -> tuple[list[tuple[str, str, str]], dict[str, bytes]]:
    rows = conn.execute(
        "SELECT e.path, e.before_hash, e.after_hash "
        "FROM file_checkpoints c "
        "JOIN checkpoint_entries e ON e.checkpoint_id = c.checkpoint_id "
        "WHERE c.thread_key = ? AND c.seq > ? "
        "ORDER BY c.seq DESC, e.rowid ASC",
        (thread_key, int(anchor["seq"])),
    ).fetchall()
    steps = [
        (str(r["path"]), str(r["before_hash"]), str(r["after_hash"]))
        for r in rows
    ]
    blobs: dict[str, bytes] = {}
    for sha in sorted({h for _, h, _ in steps if h}):
        blob = conn.execute(
            "SELECT data FROM checkpoint_blobs WHERE sha256 = ?", (sha,)
        ).fetchone()
        if blob is not None:
            blobs[sha] = bytes(blob["data"])
    return steps, blobs


def _prepare_rewind(
    target: DbTarget, *, thread_key: str, anchor_task_id: str, mode: str
) -> _RewindPlan:
    """Run every read-only check (idle, chat boundary, conflicts) up front."""
    with _connect(target, readonly=True) as conn:
        owns_tx = not conn.in_transaction
        if owns_tx:
            conn.execute("BEGIN")
        try:
            _require_thread_quiet(conn, thread_key)
            anchor = _anchor_row(conn, thread_key, anchor_task_id)
            cut = (
                _prepare_chat_cut_conn(conn, thread_key, anchor_task_id)
                if mode in ("chat", "both")
                else None
            )
            th = conn.execute(
                "SELECT thread_key, last_task_id, last_session_id, "
                "last_specialist, last_output_seq FROM threads "
                "WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
            thread_before = dict(th) if th is not None else {}
            file_plan: dict[str, bytes | None] = {}
            pre_images: dict[str, bytes | None] = {}
            conflicts: tuple[str, ...] = ()
            if mode in ("code", "both"):
                steps, blobs = _load_code_steps(conn, thread_key, anchor)
                missing = _missing_workspace_notes(
                    conn, thread_key, [s[0] for s in steps]
                )
                if missing:
                    steps = [s for s in steps if s[0] not in missing]
                file_plan, pre_images, conflicts = _plan_code_replay(
                    steps, blobs
                )
                conflicts = tuple(
                    dict.fromkeys((*conflicts, *missing.values()))
                )
            return _RewindPlan(
                mode=mode,
                cut=cut,
                file_plan=file_plan,
                pre_images=pre_images,
                conflicts=conflicts,
                thread_before=thread_before,
            )
        finally:
            if owns_tx and conn.in_transaction:
                conn.execute("ROLLBACK")


def _thread_workspace_roots(
    conn: sqlite3.Connection, thread_key: str
) -> tuple[Path, ...]:
    th = conn.execute(
        "SELECT workspace FROM threads WHERE thread_key = ?", (thread_key,)
    ).fetchone()
    if th is not None and th["workspace"]:
        return (Path(str(th["workspace"])).expanduser().resolve(),)
    return ()


def _missing_workspace_notes(
    conn: sqlite3.Connection, thread_key: str, paths: Sequence[str]
) -> dict[str, str]:
    """Map paths under a deleted workspace root (e.g. removed worktree) to a note."""
    roots = _thread_workspace_roots(conn, thread_key)
    if not roots:
        return {}
    notes: dict[str, str] = {}
    for raw_path in dict.fromkeys(paths):
        p = Path(raw_path)
        owners = [r for r in roots if r == p or r in p.parents]
        if owners and not any(r.is_dir() for r in owners):
            notes[raw_path] = f"{raw_path} (workspace missing: {owners[0]})"
    return notes


def _apply_file_plan(plan: Mapping[str, bytes | None]) -> None:
    for raw_path, data in plan.items():
        p = Path(raw_path)
        if data is None:
            p.unlink(missing_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)


def _delete_removed_tasks(
    conn: sqlite3.Connection, thread_key: str, cut: _ChatCut
) -> None:
    ids = list(cut.removed_task_ids)
    if ids:
        marks = ",".join("?" for _ in ids)
        if _has_table(conn, "search_docs"):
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
    has_search = _has_table(conn, "search_docs")
    for sid, (cutoff, _) in cut.session_cuts.items():
        if has_search:
            conn.execute(
                "DELETE FROM search_docs "
                "WHERE session_id = ? AND event_seq > ?",
                (sid, cutoff),
            )
        conn.execute(
            "DELETE FROM session_events WHERE session_id = ? AND seq > ?",
            (sid, cutoff),
        )
        refresh_session_meta(conn, sid)


def _build_backup_snapshot(
    plan: _RewindPlan,
) -> str:
    files_meta = {
        p: {
            "sha256": _sha(pre),
            "post_hash": _sha(plan.file_plan.get(p, pre)),
        }
        for p, pre in plan.pre_images.items()
    }
    cut = plan.cut
    return json.dumps(
        {
            "mode": plan.mode,
            "files": files_meta,
            "tasks": json.loads(cut.tasks_json) if cut else [],
            "ingress_events": json.loads(cut.ingress_json) if cut else [],
            "output_events": json.loads(cut.outputs_json) if cut else [],
            "session_events": (
                {
                    sid: json.loads(tail)
                    for sid, (_, tail) in cut.session_cuts.items()
                }
                if cut
                else {}
            ),
            "thread_before": plan.thread_before,
        },
        ensure_ascii=False,
    )


def _commit_rewind(
    target: DbTarget,
    *,
    thread_key: str,
    anchor_task_id: str,
    backup_id: str,
    plan: _RewindPlan,
) -> None:
    snapshot = _build_backup_snapshot(plan)
    with _connect(target, readonly=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _require_thread_quiet(conn, thread_key)
            for data in plan.pre_images.values():
                if data is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO checkpoint_blobs(sha256, data) "
                        "VALUES (?, ?)",
                        (_sha(data), data),
                    )
            conn.execute(
                "INSERT INTO rewind_backups("
                "backup_id, thread_key, anchor_task_id, snapshot_json, "
                "created_at) VALUES (?, ?, ?, ?, ?)",
                (backup_id, thread_key, anchor_task_id, snapshot, utc_now()),
            )
            prune_rewind_backups(conn, thread_key)
            if plan.cut is not None:
                cut = plan.cut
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
                conn.execute("ROLLBACK")
            raise


def _invalidate_rewind_caches(
    scheduler: Any | None, session_ids: Sequence[str]
) -> None:
    HISTORY_CACHE.clear()
    invalidate_plan_cache()
    invalidate_watch_cache()
    release = getattr(scheduler, "release_session_caches", None)
    if callable(release):
        release(session_ids)


async def rewind(
    ledger: NikaLedger,
    store: Any | None,
    *,
    thread_key: str,
    anchor_task_id: str,
    mode: str = "both",
    scheduler: Any | None = None,
) -> RewindResult:
    """Validate everything first, then restore files and/or truncate chat."""
    cleaned_mode = mode.strip().lower() or "both"
    cleaned_anchor = anchor_task_id.strip()
    if cleaned_mode not in _REWIND_MODES:
        raise RewindValidationError(f"invalid_rewind_mode:{mode}")
    if not cleaned_anchor:
        raise RewindValidationError("anchor_task_id_required")
    del store
    target = _db_target(ledger)
    backup_id = new_id("bk")
    plan = await asyncio.to_thread(
        _prepare_rewind,
        target,
        thread_key=thread_key,
        anchor_task_id=cleaned_anchor,
        mode=cleaned_mode,
    )
    if plan.file_plan:
        await asyncio.to_thread(_apply_file_plan, plan.file_plan)
    try:
        await asyncio.to_thread(
            _commit_rewind,
            target,
            thread_key=thread_key,
            anchor_task_id=cleaned_anchor,
            backup_id=backup_id,
            plan=plan,
        )
    except BaseException:
        if plan.pre_images:
            await asyncio.to_thread(_apply_file_plan, plan.pre_images)
        raise
    _invalidate_rewind_caches(
        scheduler,
        list(plan.cut.session_cuts) if plan.cut is not None else [],
    )
    removed = len(plan.cut.removed_task_ids) if plan.cut is not None else 0
    return RewindResult(
        thread_key=thread_key,
        anchor_task_id=cleaned_anchor,
        mode=cleaned_mode,
        restored=tuple(plan.file_plan),
        conflicts=plan.conflicts,
        removed_tasks=removed,
        backup_id=backup_id,
    )


def _commit_restore(
    target: DbTarget, *, thread_key: str, snapshot: Mapping[str, Any]
) -> int:
    with _connect(target, readonly=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _require_thread_quiet(conn, thread_key)
            count = restore_chat_snapshot(conn, snapshot)
            conn.execute("COMMIT")
            return count
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


async def restore_backup(
    ledger: NikaLedger,
    store: Any | None,
    *,
    thread_key: str,
    backup_id: str = "",
    scheduler: Any | None = None,
) -> RewindResult:
    """Undo a previous rewind: restore files, chat rows, and the FTS index."""
    del store
    target = _db_target(ledger)
    meta, snapshot, blobs = await asyncio.to_thread(
        load_backup_row, target, thread_key=thread_key, backup_id=backup_id
    )

    def _preflight() -> tuple[
        dict[str, bytes | None], dict[str, bytes | None], tuple[str, ...]
    ]:
        with _connect(target, readonly=True) as conn:
            _require_thread_quiet(conn, thread_key)
            plan, pre, conflicts = plan_file_restore(
                snapshot.get("files") or {}, blobs
            )
            missing = _missing_workspace_notes(conn, thread_key, list(plan))
            filtered = {p: v for p, v in plan.items() if p not in missing}
            notes = tuple(dict.fromkeys((*conflicts, *missing.values())))
            return filtered, {p: pre[p] for p in filtered}, notes

    file_plan, pre_images, conflicts = await asyncio.to_thread(_preflight)
    if file_plan:
        await asyncio.to_thread(_apply_file_plan, file_plan)
    try:
        restored_tasks = await asyncio.to_thread(
            _commit_restore, target, thread_key=thread_key, snapshot=snapshot
        )
    except BaseException:
        if pre_images:
            await asyncio.to_thread(_apply_file_plan, pre_images)
        raise
    _invalidate_rewind_caches(
        scheduler, [str(s) for s in (snapshot.get("session_events") or {})]
    )
    if restored_tasks or snapshot.get("session_events"):
        for _ in range(10):
            indexed = await ledger.index_search_backlog(
                max_rows=500, max_bytes=2_000_000
            )
            if indexed <= 0:
                break
    return RewindResult(
        thread_key=thread_key,
        anchor_task_id=meta.anchor_task_id,
        mode=f"restore:{meta.mode}",
        restored=tuple(file_plan),
        conflicts=conflicts,
        removed_tasks=restored_tasks,
        backup_id=meta.backup_id,
    )


def format_checkpoint_list(
    anchors: Sequence[CheckpointAnchor],
    backups: Sequence[RewindBackup] = (),
) -> str:
    """Render `/rewind` turn anchors and undoable backups separately."""
    if not anchors and not backups:
        return "当前话题暂无可回退锚点。"
    lines = ["可回退任务锚点（该轮结束状态，新→旧）："]
    if not anchors:
        lines.append("（暂无任务锚点）")
    for idx, a in enumerate(anchors, start=1):
        lines.append(
            f"{idx}. {a.created_at[:19]} {a.prompt or '(无摘要)'}"
            f" · 改动 {a.file_count} 文件"
        )
    lines.append("备份锚点（可 undo 反悔，新→旧）：")
    if not backups:
        lines.append("（暂无备份）")
    for b in backups:
        lines.append(
            f"- {b.backup_id} · {b.created_at[:19]} (mode={b.mode})"
            f" · /rewind restore {b.backup_id}"
        )
    lines.append(
        "用法：/rewind <序号|task_id> [code|chat|both]"
        "；反悔：/rewind undo 或 /rewind restore <backup_id>"
    )
    return "\n".join(lines)


def format_rewind_result(result: RewindResult) -> str:
    """Render `/rewind` or `/rewind undo` execution summary."""
    if result.mode.startswith("restore:"):
        parts = [
            f"已恢复备份 {result.backup_id}（还原文件 "
            f"{len(result.restored)} 个，恢复对话任务 {result.removed_tasks} 个）"
        ]
        if result.conflicts:
            names = ", ".join(result.conflicts[:5])
            parts.append(f"⚠️ 冲突已跳过（外部已修改）：{names}")
        return "；".join(parts)
    parts = [f"已回退到锚点 {result.anchor_task_id}（mode={result.mode}）"]
    if result.mode in ("code", "both"):
        parts.append(f"还原文件 {len(result.restored)} 个")
        if result.conflicts:
            names = ", ".join(result.conflicts[:5])
            parts.append(f"⚠️ 冲突已跳过（外部已修改，未覆盖）：{names}")
    if result.mode in ("chat", "both"):
        parts.append(f"移除后续对话任务 {result.removed_tasks} 个")
    parts.append(f"备份锚点：{result.backup_id}（反悔：/rewind undo）")
    return "；".join(parts)


def _resolve_anchor_ref(anchors: Sequence[CheckpointAnchor], ref: str) -> str:
    if not ref.isdigit():
        return ref
    idx = int(ref)
    if idx < 1 or idx > len(anchors):
        raise RewindValidationError(
            f"序号超出范围（当前共 {len(anchors)} 个锚点）"
        )
    return anchors[idx - 1].task_id


def _undo_backup_id(tokens: Sequence[str]) -> str | None:
    if len(tokens) == 2 and tokens[1].lower() == "undo":
        return ""
    if len(tokens) == 3 and tokens[1].lower() == "restore":
        return tokens[2]
    return None


async def handle_rewind_command(
    text: str,
    *,
    ledger: NikaLedger,
    thread_key: str,
    store: Any | None = None,
    scheduler: Any | None = None,
) -> str:
    """Parse `/rewind`, `/rewind undo`, `/rewind restore <id>`, or rewind."""
    tokens = text.strip().split()
    if len(tokens) == 1:
        anchors, backups = await asyncio.gather(
            list_checkpoints(ledger, thread_key),
            list_rewind_backups(ledger, thread_key),
        )
        return format_checkpoint_list(anchors, backups)
    usage = (
        "用法：/rewind <序号|task_id> [code|chat|both]"
        "；反悔：/rewind undo 或 /rewind restore <backup_id>"
    )
    undo_id = _undo_backup_id(tokens)
    mode = tokens[2] if len(tokens) == 3 else "both"
    try:
        if undo_id is not None:
            result = await restore_backup(
                ledger,
                store,
                thread_key=thread_key,
                backup_id=undo_id,
                scheduler=scheduler,
            )
        else:
            if len(tokens) > 3 or mode not in _REWIND_MODES:
                return usage
            anchors = await list_checkpoints(ledger, thread_key)
            anchor = _resolve_anchor_ref(anchors, tokens[1])
            result = await rewind(
                ledger,
                store,
                thread_key=thread_key,
                anchor_task_id=anchor,
                mode=mode,
                scheduler=scheduler,
            )
    except RewindBusyError:
        return _BUSY_MESSAGE
    except RewindBackupError:
        return "未找到可恢复的备份锚点。"
    except RewindNotFoundError:
        return f"未找到锚点：{tokens[1]}"
    except RewindError as exc:
        return f"回退失败：{exc}"
    return format_rewind_result(result)
