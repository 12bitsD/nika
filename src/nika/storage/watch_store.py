"""Watch and schedule SQLite queries, state transitions, and wake claiming."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4

from nextloop import new_id, utc_now

from nika.contracts import (
    TASK_OPEN_STATUSES,
    OutputEvent,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.error_view import redact_display_text

from .ledger_records import (
    WATCH_AUTONOMIES,
    WATCH_STATES,
    ChildTaskSpec,
    ScheduleRecord,
    TaskRecord,
    WatchEventRecord,
    WatchRecord,
    _row_to_output,
    _row_to_watch,
    _row_to_watch_event,
    _watch_to_schedule,
    auto_title_from_prompt,
    normalize_watch_target_source,
    truncate_thread_title,
)
from .watch_expr import validate_expr
from .watch_fsm import TERMINAL_WATCH_STATES as _WATCH_TERMINAL_STATES
from .watch_fsm import WatchSnapshot, step_watch


class _WakeTaskWriter(Protocol):
    """Locked task/thread writers supplied by NikaLedger on the same connection."""

    def _insert_task_locked(
        self,
        spec: ChildTaskSpec,
        now: str,
        *,
        session_id: str | None = None,
        granted_approval_scope: str = "",
    ) -> TaskRecord: ...

    def _resident_session_id_locked(
        self, conn: sqlite3.Connection, *, thread_key: str, specialist: str
    ) -> str | None: ...

    def _bind_active_thread_locked(
        self,
        thread_key: str,
        task_id: str | None,
        now: str,
        *,
        source: str | None = None,
        workspace: str | None = None,
        focus_specialist: str | None = None,
        bind_active: bool = True,
    ) -> None: ...


def _task_status_in(statuses: frozenset[TaskStatus]) -> str:
    return ", ".join(f"'{s.value}'" for s in TaskStatus if s in statuses)


def _parse_utc_iso(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return (
        parsed.replace(tzinfo=UTC)
        if parsed.tzinfo is None
        else parsed.astimezone(UTC)
    )


_WATCH_OPEN_TASK_STATUSES: frozenset[TaskStatus] = TASK_OPEN_STATUSES


_WATCH_SUSPENDED_STATUSES = TASK_OPEN_STATUSES | {TaskStatus.BLOCKED}


_WATCH_SUSPENDED_STATUS_IN = _task_status_in(_WATCH_SUSPENDED_STATUSES)


_WATCH_LEASE_SECONDS = 1800


_WATCH_REASON_CAP = 20


_WATCH_NOTE_CAP = 50


class _Unset:
    pass


_UNSET = _Unset()


def _due_window(now_iso: str) -> tuple[str, str]:
    utc_dt = _parse_utc_iso(now_iso)
    prefix_bound = utc_dt.strftime("%Y-%m-%dT%H:%M:%S") + "~"
    return prefix_bound, utc_dt.isoformat()


def list_due_watches(
    conn: sqlite3.Connection, now_iso: str
) -> tuple[WatchRecord, ...]:
    """Indexed range scan for sleeping watches due at or before now_iso."""
    bound, utc_iso = _due_window(now_iso)
    rows = conn.execute(
        "SELECT * FROM watches "
        "WHERE state IN ('sleeping', 'waiting_event') "
        "AND next_check_at IS NOT NULL "
        "AND next_check_at <= ? "
        "AND julianday(next_check_at) <= julianday(?) "
        "ORDER BY julianday(next_check_at) ASC, rowid ASC",
        (bound, utc_iso),
    ).fetchall()
    return tuple(_row_to_watch(r) for r in rows)


def list_due_schedules(
    conn: sqlite3.Connection, now_iso: str
) -> tuple[ScheduleRecord, ...]:
    """Return enabled schedules whose next_check_at <= now_iso."""
    return tuple(_watch_to_schedule(w) for w in list_due_watches(conn, now_iso))


def list_schedules(
    conn: sqlite3.Connection, *, include_disabled: bool = False
) -> tuple[ScheduleRecord, ...]:
    """List schedule-backed watches projected as ScheduleRecords."""
    sql = "SELECT * FROM watches WHERE schedule_id IS NOT NULL "
    if not include_disabled:
        sql += (
            "AND state NOT IN ('paused', 'done', 'failed') "
            "AND NOT (wake_count > 0 AND next_check_at IS NULL "
            "AND json_extract(wake_spec_json, '$.kind') = 'once') "
        )
    rows = conn.execute(
        sql + "ORDER BY next_check_at ASC, rowid ASC"
    ).fetchall()
    return tuple(_watch_to_schedule(_row_to_watch(r)) for r in rows)


def delete_schedule(conn: sqlite3.Connection, schedule_id: str) -> bool:
    """Delete a schedule-backed watch by schedule_id."""
    return (
        conn.execute(
            "DELETE FROM watches WHERE schedule_id = ?",
            (schedule_id,),
        ).rowcount
        > 0
    )


def advance_schedule(
    conn: sqlite3.Connection,
    schedule_id: str,
    *,
    last_run_at: str,
    next_run_at: str,
    enabled: bool,
) -> bool:
    """Advance schedule timestamps or pause/disable it atomically."""
    return (
        conn.execute(
            "UPDATE watches SET last_run_at = ?, next_check_at = ?, "
            "state = CASE "
            "WHEN state IN ('active', 'need_decision') THEN state "
            "WHEN ? = 1 THEN 'sleeping' ELSE 'paused' END, "
            "updated_at = ? WHERE schedule_id = ?",
            (
                last_run_at,
                next_run_at,
                1 if enabled else 0,
                utc_now(),
                schedule_id,
            ),
        ).rowcount
        > 0
    )


def create_watch(
    conn: sqlite3.Connection,
    *,
    owner_thread_key: str,
    name: str,
    goal: str,
    step_prompt: str = "",
    wake_spec: Mapping[str, Any] | None = None,
    match_expr: str = "true",
    until_expr: str = "false",
    check_spec: Mapping[str, Any] | None = None,
    autonomy: str = "read_only",
    state: str = "sleeping",
    next_check_at: str | None = None,
    max_wakes: int = 0,
    token_budget: int = 0,
    target_source: str = "web",
) -> WatchRecord:
    """Validate and insert a durable Watch definition."""
    cleaned_name = name.strip()
    cleaned_goal = goal.strip()
    if not cleaned_name or not cleaned_goal:
        raise ValueError("watch name and goal must be non-empty")
    if autonomy not in WATCH_AUTONOMIES:
        raise ValueError(f"invalid watch autonomy: {autonomy}")
    cleaned_target = normalize_watch_target_source(target_source, default="web")
    if state not in WATCH_STATES:
        raise ValueError(f"invalid watch state: {state}")
    if max_wakes < 0 or token_budget < 0:
        raise ValueError("watch budgets must be >= 0 (0 = unlimited)")
    match = match_expr.strip() or "true"
    until = until_expr.strip() or "false"
    validate_expr(match)
    validate_expr(until)
    wid = new_id("watch")
    now = utc_now()
    prompt = step_prompt.strip() or cleaned_goal
    conn.execute(
        "INSERT INTO watches("
        "watch_id, owner_thread_key, name, goal, step_prompt, "
        "wake_spec_json, match_expr, until_expr, check_spec_json, "
        "autonomy, state, next_check_at, max_wakes, token_budget, "
        "target_source, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            wid,
            owner_thread_key.strip(),
            cleaned_name,
            cleaned_goal,
            prompt,
            json.dumps(dict(wake_spec or {}), ensure_ascii=False),
            match,
            until,
            json.dumps(dict(check_spec or {}), ensure_ascii=False),
            autonomy,
            state,
            next_check_at,
            max_wakes,
            token_budget,
            cleaned_target,
            now,
            now,
        ),
    )
    row = conn.execute(
        "SELECT * FROM watches WHERE watch_id = ?", (wid,)
    ).fetchone()
    assert row is not None
    return _row_to_watch(row)


def get_watch(conn: sqlite3.Connection, watch_id: str) -> WatchRecord | None:
    """Fetch one watch by primary key."""
    row = conn.execute(
        "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
    ).fetchone()
    return _row_to_watch(row) if row is not None else None


def get_watch_by_schedule(
    conn: sqlite3.Connection, schedule_id: str
) -> WatchRecord | None:
    """Fetch the schedule-backed watch row for schedule_id."""
    row = conn.execute(
        "SELECT * FROM watches WHERE schedule_id = ?", (schedule_id,)
    ).fetchone()
    return _row_to_watch(row) if row is not None else None


def list_leased_watches(
    conn: sqlite3.Connection,
) -> tuple[WatchRecord, ...]:
    """Return all watches currently holding a task lease (indexed)."""
    rows = conn.execute(
        "SELECT * FROM watches WHERE lease_task_id IS NOT NULL "
        "ORDER BY created_at ASC, rowid ASC"
    ).fetchall()
    return tuple(_row_to_watch(r) for r in rows)


def list_event_watches(
    conn: sqlite3.Connection,
) -> tuple[WatchRecord, ...]:
    """Return non-terminal watches subscribed to github/internal events."""
    rows = conn.execute(
        "SELECT * FROM watches WHERE state IN "
        "('sleeping', 'waiting_event', 'active', 'need_decision') "
        "AND (wake_spec_json LIKE '%\"github\"%' "
        "OR wake_spec_json LIKE '%\"internal\"%') "
        "ORDER BY created_at ASC, rowid ASC"
    ).fetchall()
    return tuple(_row_to_watch(r) for r in rows)


def list_watches(
    conn: sqlite3.Connection, *, states: Sequence[str] | None = None
) -> tuple[WatchRecord, ...]:
    """List watches ordered by creation, optionally filtered by state."""
    if states is not None:
        if not states:
            return ()
        marks = ", ".join("?" for _ in states)
        rows = conn.execute(
            f"SELECT * FROM watches WHERE state IN ({marks}) "
            "ORDER BY created_at ASC, rowid ASC",
            tuple(states),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM watches ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
    return tuple(_row_to_watch(r) for r in rows)


def list_watches_enriched(
    conn: sqlite3.Connection,
) -> list[dict[str, Any]]:
    """List watches with lease status, group, and recent runs."""
    rows = conn.execute(
        "SELECT w.*, th.group_id AS group_id, "
        "tg.name AS group_name FROM watches w "
        "LEFT JOIN threads th ON th.thread_key = w.owner_thread_key "
        "LEFT JOIN thread_groups tg ON tg.group_id = th.group_id "
        "ORDER BY w.created_at ASC, w.rowid ASC"
    ).fetchall()
    if not rows:
        return []
    lease_ids = [str(r["lease_task_id"]) for r in rows if r["lease_task_id"]]
    leases: dict[str, str] = {}
    for start in range(0, len(lease_ids), 200):
        chunk = lease_ids[start : start + 200]
        marks = ", ".join("?" for _ in chunk)
        for t in conn.execute(
            f"SELECT task_id, status FROM tasks WHERE task_id IN ({marks})",
            chunk,
        ).fetchall():
            leases[str(t["task_id"])] = str(t["status"])
    recent: dict[str, list[dict[str, Any]]] = {}
    recent_sql = (
        "SELECT task_id, thread_key, status, created_at, updated_at, "
        "prompt, summary, stop_reason "
        "FROM tasks WHERE watch_id = ? AND kind = 'ingress' "
        "ORDER BY created_at DESC, task_id DESC LIMIT 3"
    )
    for row in rows:
        wid = str(row["watch_id"])
        runs = []
        for r in conn.execute(recent_sql, (wid,)).fetchall():
            title = auto_title_from_prompt(
                redact_display_text(str(r["prompt"] or ""))
            )
            err = ""
            if str(r["status"]) in (
                "failed",
                "blocked",
                "interrupted",
                "need_decision",
            ):
                err = truncate_thread_title(
                    redact_display_text(
                        str(r["summary"] or r["stop_reason"] or "")
                    ),
                    limit=120,
                )
            runs.append(
                {
                    "task_id": str(r["task_id"]),
                    "thread_key": str(r["thread_key"]),
                    "status": str(r["status"]),
                    "created_at": str(r["created_at"]),
                    "updated_at": str(r["updated_at"] or r["created_at"]),
                    "title": truncate_thread_title(title, limit=60),
                    "error_summary": err,
                }
            )
        if runs:
            recent[wid] = runs
    out: list[dict[str, Any]] = []
    open_values = {s.value for s in TASK_OPEN_STATUSES}
    for r in rows:
        w = _row_to_watch(r)
        lease_status = leases.get(w.lease_task_id) if w.lease_task_id else None
        is_open = lease_status in open_values
        budget_exhausted = bool(
            (w.max_wakes > 0 and w.wake_count >= w.max_wakes)
            or (w.token_budget > 0 and w.tokens_used >= w.token_budget)
        )
        runs = recent.get(w.watch_id, [])
        failure_summary = next(
            (x["error_summary"] for x in runs if x["error_summary"]),
            "",
        )
        out.append(
            {
                "watch": w,
                "lease_open": is_open,
                "lease_status": lease_status if is_open else None,
                "active_task_id": (w.lease_task_id if is_open else None),
                "group_id": (str(r["group_id"]) if r["group_id"] else None),
                "group_name": (
                    str(r["group_name"]) if r["group_name"] else None
                ),
                "recent_runs": runs,
                "budget_exhausted": budget_exhausted,
                "failure_summary": failure_summary,
            }
        )
    return out


def delete_watch_safe(conn: sqlite3.Connection, key: str) -> str:
    """Atomically delete an ended/paused watch with no open tasks."""
    open_vals = sorted(s.value for s in TASK_OPEN_STATUSES)
    open_in = ", ".join(f"'{v}'" for v in open_vals)
    row = conn.execute(
        "SELECT * FROM watches WHERE watch_id = ? OR schedule_id = ? LIMIT 1",
        (key, key),
    ).fetchone()
    if row is None:
        return "not_found"
    w = _row_to_watch(row)
    if w.state not in ("done", "failed", "paused"):
        return "active"
    if w.lease_task_id:
        lease = conn.execute(
            "SELECT status FROM tasks WHERE task_id = ?",
            (w.lease_task_id,),
        ).fetchone()
        if lease is not None and str(lease["status"]) in {
            s.value for s in TASK_OPEN_STATUSES
        }:
            return "lease_active"
    keys = {w.owner_thread_key, f"watch:{w.watch_id}"}
    if w.schedule_id:
        keys.add(f"cron:{w.schedule_id}")
    marks = ", ".join("?" for _ in keys)
    params: list[Any] = sorted(keys)
    busy = conn.execute(
        f"SELECT 1 FROM tasks WHERE (thread_key IN ({marks}) "
        "OR watch_id = ?) "
        f"AND status IN ({open_in}) LIMIT 1",
        (*params, w.watch_id),
    ).fetchone()
    if busy is not None:
        return "busy"
    conn.execute("DELETE FROM watches WHERE watch_id = ?", (w.watch_id,))
    if w.schedule_id:
        has_sched = conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='schedules'"
        ).fetchone()
        if has_sched is not None:
            conn.execute(
                "DELETE FROM schedules WHERE schedule_id = ?",
                (w.schedule_id,),
            )
    return "deleted"


def _advance_manual_lease_marker(
    conn: sqlite3.Connection, watch_id: str, new_lease_task_id: str
) -> str | None:
    """Carry a manual run_now episode marker across a same-episode lease handoff.

    Returns serialized last_receipt_json when the current lease holds a manual
    marker, otherwise None (leave last_receipt_json untouched).
    """
    row = conn.execute(
        "SELECT lease_task_id, last_receipt_json FROM watches WHERE watch_id = ?",
        (watch_id,),
    ).fetchone()
    if row is None:
        return None
    cur_lease = str(row["lease_task_id"] or "")
    if not cur_lease or cur_lease == new_lease_task_id:
        return None
    try:
        receipt = json.loads(str(row["last_receipt_json"] or "{}"))
    except ValueError:
        return None
    if not isinstance(receipt, dict):
        return None
    if not receipt.get("_manual_prev_state") or (
        receipt.get("_manual_lease_task_id") != cur_lease
    ):
        return None
    receipt["_manual_lease_task_id"] = new_lease_task_id
    return json.dumps(receipt, ensure_ascii=False)


def update_watch_state(
    conn: sqlite3.Connection,
    watch_id: str,
    state: str,
    *,
    next_check_at: str | None | _Unset = _UNSET,
    release_lease: bool = False,
    lease_task_id: str | None = None,
    lease_until: str | None = None,
    dirty: bool | None = None,
    last_receipt: Mapping[str, Any] | None = None,
    consecutive_failures: int | None = None,
    tokens_used: int | None = None,
    expected_lease_task_id: str | None = None,
) -> WatchRecord | None:
    """Transition watch state and update scheduling/receipt metadata."""
    if state not in WATCH_STATES:
        raise ValueError(f"invalid watch state: {state}")
    sets = ["state = ?", "updated_at = ?"]
    params: list[Any] = [state, utc_now()]
    if isinstance(next_check_at, _Unset):
        if state in ("paused", "done", "failed", "need_decision"):
            sets.append("next_check_at = NULL")
    else:
        sets.append("next_check_at = ?")
        params.append(next_check_at)
    if release_lease:
        sets.extend(["lease_task_id = NULL", "lease_until = NULL"])
    elif lease_task_id is not None:
        sets.append("lease_task_id = ?")
        params.append(lease_task_id)
    if not release_lease and lease_until is not None:
        sets.append("lease_until = ?")
        params.append(lease_until)
    if dirty is not None:
        sets.append("dirty = ?")
        params.append(int(dirty))
    if last_receipt is not None:
        sets.append("last_receipt_json = ?")
        params.append(json.dumps(dict(last_receipt), ensure_ascii=False))
    elif not release_lease and lease_task_id is not None:
        carried = _advance_manual_lease_marker(conn, watch_id, lease_task_id)
        if carried is not None:
            sets.append("last_receipt_json = ?")
            params.append(carried)
    if consecutive_failures is not None:
        sets.append("consecutive_failures = ?")
        params.append(consecutive_failures)
    if tokens_used is not None:
        sets.append("tokens_used = ?")
        params.append(tokens_used)
    params.append(watch_id)
    where = "watch_id = ?"
    if expected_lease_task_id is not None:
        where += " AND lease_task_id = ?"
        params.append(expected_lease_task_id)
    cur = conn.execute(
        f"UPDATE watches SET {', '.join(sets)} WHERE {where}",
        tuple(params),
    )
    if cur.rowcount == 0:
        return None
    row = conn.execute(
        "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
    ).fetchone()
    assert row is not None
    return _row_to_watch(row)


def approve_watch_plan_locked(
    conn: sqlite3.Connection, thread_key: str, plan_json: str
) -> str | None:
    wid = ""
    plan_watch: Mapping[str, Any] = {}
    if thread_key.startswith("watch:"):
        wid = thread_key.split(":", 1)[1]
    if plan_json:
        try:
            parsed = json.loads(plan_json)
        except ValueError:
            parsed = {}
        if isinstance(parsed, Mapping):
            raw_w = parsed.get("watch")
            if isinstance(raw_w, Mapping):
                plan_watch = raw_w
                if not wid:
                    wid = str(raw_w.get("watch_id") or "").strip()
    if not wid:
        row = conn.execute(
            "SELECT watch_id FROM watches WHERE owner_thread_key = ? "
            "AND schedule_id IS NULL "
            "AND state IN ('planning', 'need_decision') "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (thread_key,),
        ).fetchone()
        if row is None:
            return None
        wid = str(row["watch_id"])
    cur = conn.execute(
        "SELECT state, wake_spec_json, schedule_id, check_spec_json "
        "FROM watches WHERE watch_id = ?",
        (wid,),
    ).fetchone()
    if cur is None or cur["schedule_id"] is not None:
        return None
    now = utc_now()
    wake_spec: dict[str, Any] = json.loads(str(cur["wake_spec_json"] or "{}"))
    interval = plan_watch.get("wake_interval_sec") or plan_watch.get(
        "interval_sec"
    )
    if interval:
        wake_spec["interval_sec"] = max(5, int(interval))
    if plan_watch.get("cron"):
        wake_spec["cron"] = str(plan_watch["cron"])
    sets = [
        "state = 'sleeping'",
        "next_check_at = ?",
        "lease_task_id = NULL",
        "lease_until = NULL",
        "wake_spec_json = ?",
        "updated_at = ?",
    ]
    params: list[Any] = [
        now,
        json.dumps(wake_spec, ensure_ascii=False),
        now,
    ]
    match = str(plan_watch.get("match") or "").strip()
    if match:
        validate_expr(match)
        sets.append("match_expr = ?")
        params.append(match)
    until = str(plan_watch.get("until") or "").strip()
    if until:
        validate_expr(until)
        sets.append("until_expr = ?")
        params.append(until)
    autonomy = str(plan_watch.get("autonomy") or "").strip()
    if autonomy in WATCH_AUTONOMIES:
        sets.append("autonomy = ?")
        params.append(autonomy)
    check_spec: dict[str, Any] = json.loads(str(cur["check_spec_json"] or "{}"))
    plan_argv = plan_watch.get("check_argv")
    if isinstance(plan_argv, list) and plan_argv:
        check_spec["argv"] = [str(a) for a in plan_argv][:64]
    if check_spec.get("argv"):
        check_spec["approved"] = True
        sets.append("check_spec_json = ?")
        params.append(json.dumps(check_spec, ensure_ascii=False))
    params.append(wid)
    conn.execute(
        f"UPDATE watches SET {', '.join(sets)} WHERE watch_id = ?",
        tuple(params),
    )
    conn.execute(
        "UPDATE threads SET execution_mode = 'normal' WHERE thread_key = ?",
        (f"watch:{wid}",),
    )
    conn.execute(
        "UPDATE tasks SET plan_taint = 0 WHERE watch_id = ?",
        (wid,),
    )
    return wid


def release_watch_lease(
    conn: sqlite3.Connection,
    watch_id: str,
    *,
    expected_task_id: str | None = None,
) -> bool:
    """Clear a finished or orphaned watch lease (optional CAS on task)."""
    if expected_task_id is not None:
        cur = conn.execute(
            "UPDATE watches SET lease_task_id = NULL, "
            "lease_until = NULL, updated_at = ? "
            "WHERE watch_id = ? AND lease_task_id = ?",
            (utc_now(), watch_id, expected_task_id),
        )
    else:
        cur = conn.execute(
            "UPDATE watches SET lease_task_id = NULL, "
            "lease_until = NULL, updated_at = ? WHERE watch_id = ?",
            (utc_now(), watch_id),
        )
    return cur.rowcount > 0


def merge_watch_cursor(
    conn: sqlite3.Connection,
    watch_id: str,
    patch: Mapping[str, Any],
    standing_note: str | None = None,
    *,
    allow_poller: bool = False,
) -> WatchRecord | None:
    """Atomically merge cursor keys and optionally append a standing note."""
    row = conn.execute(
        "SELECT * FROM watches WHERE watch_id = ?",
        (watch_id,),
    ).fetchone()
    if row is None:
        return None
    if not allow_poller and str(row["state"]) in (
        "paused",
        "done",
        "failed",
    ):
        return _row_to_watch(row)
    cursor: dict[str, Any] = json.loads(str(row["cursor_json"] or "{}"))
    poller_state = (
        dict(cursor["_poller"])
        if isinstance(cursor.get("_poller"), Mapping)
        else {}
    )
    if allow_poller:
        clean_patch = dict(patch)
        raw_poller = clean_patch.get("_poller")
        if isinstance(raw_poller, Mapping):
            poller_state.update(raw_poller)
            clean_patch["_poller"] = poller_state
        cursor.update(clean_patch)
    else:
        cursor.update(
            {k: v for k, v in patch.items() if not str(k).startswith("_")}
        )
        if poller_state or "_poller" in cursor:
            cursor["_poller"] = poller_state
    notes: list[str] = json.loads(str(row["standing_notes_json"] or "[]"))
    if standing_note is not None and standing_note.strip():
        note = standing_note.strip()[:500]
        notes = [*notes, note][-_WATCH_NOTE_CAP:]
    conn.execute(
        "UPDATE watches SET cursor_json = ?, standing_notes_json = ?, "
        "updated_at = ? WHERE watch_id = ?",
        (
            json.dumps(cursor, ensure_ascii=False),
            json.dumps(notes, ensure_ascii=False),
            utc_now(),
            watch_id,
        ),
    )
    updated = conn.execute(
        "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
    ).fetchone()
    assert updated is not None
    return _row_to_watch(updated)


def claim_watch_work(
    conn: sqlite3.Connection,
    watch_id: str,
    key: str,
    meta: Mapping[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically claim a work key once; returns (claimed, work_keys)."""
    cleaned = key.strip()
    if not cleaned:
        raise ValueError("work key must be non-empty")
    row = conn.execute(
        "SELECT state, work_keys_json FROM watches WHERE watch_id = ?",
        (watch_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"Watch not found: {watch_id}")
    work_keys: dict[str, Any] = json.loads(str(row["work_keys_json"] or "{}"))
    if str(row["state"]) in ("paused", "done", "failed"):
        return False, work_keys
    if cleaned in work_keys:
        return False, work_keys
    now = utc_now()
    entry = dict(meta or {})
    entry.setdefault("claimed_at", now)
    work_keys[cleaned] = entry
    conn.execute(
        "UPDATE watches SET work_keys_json = ?, updated_at = ? "
        "WHERE watch_id = ?",
        (json.dumps(work_keys, ensure_ascii=False), now, watch_id),
    )
    return True, work_keys


def insert_watch_event(
    conn: sqlite3.Connection,
    *,
    source: str,
    kind: str,
    payload: Mapping[str, Any],
    dedup_key: str,
    watch_id: str = "",
    event_id: str | None = None,
) -> bool:
    """Insert an external/internal event once (dedup_key UNIQUE)."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO watch_events("
        "event_id, dedup_key, source, kind, watch_id, "
        "payload_json, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            event_id or new_id("wevt"),
            dedup_key,
            source,
            kind,
            watch_id,
            json.dumps(dict(payload), ensure_ascii=False),
            utc_now(),
        ),
    )
    return cur.rowcount > 0


def list_watch_events(
    conn: sqlite3.Connection,
    watch_id: str,
    *,
    after_row_id: int = 0,
    limit: int = 10,
    newest_first: bool = True,
) -> tuple[WatchEventRecord, ...]:
    """Return events for one watch (optionally strictly after row_id)."""
    order = "DESC" if newest_first else "ASC"
    rows = conn.execute(
        "SELECT *, rowid AS row_id FROM watch_events "
        f"WHERE watch_id = ? AND rowid > ? ORDER BY rowid {order} LIMIT ?",
        (watch_id, after_row_id, limit),
    ).fetchall()
    return tuple(_row_to_watch_event(r) for r in rows)


def mark_watch_dirty(
    conn: sqlite3.Connection, watch_id: str, reason: str
) -> bool:
    """Coalesce a wake reason without claiming the lease (debounce)."""
    row = conn.execute(
        "SELECT watch_id, state, wake_reason_json FROM watches "
        "WHERE watch_id = ?",
        (watch_id,),
    ).fetchone()
    if row is None or str(row["state"]) in _WATCH_TERMINAL_STATES:
        return False
    _coalesce_watch_wake(conn, row, reason, utc_now())
    return True


def list_recent_output_events(
    conn: sqlite3.Connection, *, after_seq: int = 0, limit: int = 200
) -> tuple[OutputEvent, ...]:
    """Read output events across all threads strictly after after_seq."""
    rows = conn.execute(
        "SELECT * FROM output_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
        (after_seq, limit),
    ).fetchall()
    return tuple(_row_to_output(r) for r in rows)


def list_lifecycle_output_events(
    conn: sqlite3.Connection,
    kinds: Sequence[str],
    *,
    after_seq: int,
    until_seq: int,
    limit: int = 200,
) -> tuple[OutputEvent, ...]:
    """Read only matching lifecycle rows, skipping step/delta payloads in SQL."""
    if not kinds or limit <= 0 or after_seq >= until_seq:
        return ()
    marks = ",".join("?" for _ in kinds)
    rows = conn.execute(
        "SELECT * FROM output_events "
        f"WHERE seq > ? AND seq <= ? AND kind IN ({marks}) "
        "ORDER BY seq ASC LIMIT ?",
        (after_seq, until_seq, *kinds, limit),
    ).fetchall()
    return tuple(_row_to_output(r) for r in rows)


def update_watch_spec(
    conn: sqlite3.Connection,
    watch_id: str,
    *,
    wake_spec: Mapping[str, Any] | None = None,
    match_expr: str | None = None,
    until_expr: str | None = None,
    check_spec: Mapping[str, Any] | None = None,
    autonomy: str | None = None,
    step_prompt: str | None = None,
    target_source: str | None = None,
) -> WatchRecord | None:
    """Update validated watch spec fields (e.g. from an approved plan)."""
    if autonomy is not None and autonomy not in WATCH_AUTONOMIES:
        raise ValueError(f"invalid watch autonomy: {autonomy}")
    cleaned_target = (
        normalize_watch_target_source(target_source, default="web")
        if target_source is not None
        else None
    )
    if match_expr is not None:
        validate_expr(match_expr)
    if until_expr is not None:
        validate_expr(until_expr)
    sets = ["updated_at = ?"]
    params: list[Any] = [utc_now()]
    fields: tuple[tuple[str, Any], ...] = (
        (
            "wake_spec_json",
            json.dumps(dict(wake_spec), ensure_ascii=False)
            if wake_spec is not None
            else None,
        ),
        ("match_expr", match_expr),
        ("until_expr", until_expr),
        (
            "check_spec_json",
            json.dumps(dict(check_spec), ensure_ascii=False)
            if check_spec is not None
            else None,
        ),
        ("autonomy", autonomy),
        ("step_prompt", step_prompt),
        ("target_source", cleaned_target),
    )
    for col, val in fields:
        if val is not None:
            sets.append(f"{col} = ?")
            params.append(val)
    params.append(watch_id)
    cur = conn.execute(
        f"UPDATE watches SET {', '.join(sets)} WHERE watch_id = ?",
        tuple(params),
    )
    if cur.rowcount == 0:
        return None
    row = conn.execute(
        "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
    ).fetchone()
    assert row is not None
    return _row_to_watch(row)


def _coalesce_watch_wake(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    reason: str,
    now: str,
) -> None:
    reasons: list[str] = json.loads(str(row["wake_reason_json"] or "[]"))
    cleaned = reason.strip()[:200]
    if cleaned and (not reasons or reasons[-1] != cleaned):
        reasons = [*reasons, cleaned][-_WATCH_REASON_CAP:]
    conn.execute(
        "UPDATE watches SET dirty = 1, wake_reason_json = ?, "
        "updated_at = ? WHERE watch_id = ?",
        (
            json.dumps(reasons, ensure_ascii=False),
            now,
            str(row["watch_id"]),
        ),
    )


def try_wake_watch(
    conn: sqlite3.Connection,
    watch_id: str,
    reason: str,
    ingest_prompt: str,
    *,
    lease_seconds: int = _WATCH_LEASE_SECONDS,
    reply_target: ReplyTarget | None = None,
    task_writer: _WakeTaskWriter,
    manual: bool = False,
) -> TaskRecord | None:
    """Atomically claim single-flight lease and enqueue a watch turn."""
    row = conn.execute(
        "SELECT * FROM watches WHERE watch_id = ?", (watch_id,)
    ).fetchone()
    if row is None:
        return None
    state = str(row["state"])
    manual_terminal = (
        reason.startswith("manual:") and state in _WATCH_TERMINAL_STATES
    )
    if state in _WATCH_TERMINAL_STATES and not manual_terminal:
        return None
    now = utc_now()
    spec = json.loads(str(row["wake_spec_json"] or "{}"))
    schedule_id = str(row["schedule_id"]) if row["schedule_id"] else None
    max_wakes = int(row["max_wakes"] or 0)
    wake_count = int(row["wake_count"] or 0)
    token_budget = int(row["token_budget"] or 0)
    tokens_used = int(row["tokens_used"] or 0)
    budget_out = (max_wakes > 0 and wake_count >= max_wakes) or (
        token_budget > 0 and tokens_used >= token_budget
    )
    fsm = WatchSnapshot(
        state=state,
        dirty=bool(row["dirty"]),
        lease="none",
        fails=int(row["consecutive_failures"] or 0),
        schedule_kind=(str(spec.get("kind") or "") if schedule_id else ""),
        budget_exhausted=budget_out,
        has_woken=wake_count > 0,
    )
    if state in ("active", "need_decision"):
        step_watch(fsm, "timer_tick")
        _coalesce_watch_wake(conn, row, reason, now)
        return None
    gate = step_watch(fsm, "claim_wake")
    if gate.notice == "budget":
        conn.execute(
            "UPDATE watches SET state = ?, next_check_at = NULL, "
            "updated_at = ? WHERE watch_id = ?",
            (gate.snap.state, now, watch_id),
        )
        return None
    now_dt = _parse_utc_iso(now)
    lease_task_id = row["lease_task_id"]
    lease_until = row["lease_until"]
    if (
        lease_task_id
        and lease_until
        and _parse_utc_iso(str(lease_until)) > now_dt
    ):
        leased = conn.execute(
            "SELECT status FROM tasks WHERE task_id = ?",
            (str(lease_task_id),),
        ).fetchone()
        if (
            leased is not None
            and str(leased["status"]) in _WATCH_OPEN_TASK_STATUSES
        ):
            _coalesce_watch_wake(conn, row, reason, now)
            return None
    thread_key = f"cron:{schedule_id}" if schedule_id else f"watch:{watch_id}"
    open_row = conn.execute(
        "SELECT task_id, status FROM tasks WHERE thread_key = ? "
        "AND kind != 'consult' AND status IN "
        f"({_WATCH_SUSPENDED_STATUS_IN}) "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (thread_key,),
    ).fetchone()
    if open_row is not None:
        open_status = str(open_row["status"])
        if open_status in ("need_decision", "blocked"):
            conn.execute(
                "UPDATE watches SET state = 'need_decision', "
                "lease_task_id = ?, next_check_at = NULL "
                "WHERE watch_id = ?",
                (str(open_row["task_id"]), watch_id),
            )
        else:
            lease_exp = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
            keep_check = "next_check_at" if schedule_id else "NULL"
            conn.execute(
                "UPDATE watches SET state = 'active', "
                "lease_task_id = ?, lease_until = ?, "
                f"next_check_at = {keep_check} WHERE watch_id = ?",
                (str(open_row["task_id"]), lease_exp, watch_id),
            )
        carried = _advance_manual_lease_marker(
            conn, watch_id, str(open_row["task_id"])
        )
        if carried is not None:
            conn.execute(
                "UPDATE watches SET last_receipt_json = ? WHERE watch_id = ?",
                (carried, watch_id),
            )
        _coalesce_watch_wake(conn, row, reason, now)
        return None
    planning = state == "planning"
    mode = "plan" if planning else "normal"
    conn.execute(
        "INSERT OR IGNORE INTO threads("
        "thread_key, source, custom_title, execution_mode, updated_at"
        ") VALUES (?, 'cron', ?, ?, ?)",
        (
            thread_key,
            truncate_thread_title(str(row["name"])),
            mode,
            now,
        ),
    )
    sid = task_writer._resident_session_id_locked(
        conn, thread_key=thread_key, specialist="main"
    )
    next_wake = wake_count + 1
    if schedule_id:
        if manual:
            event_id = f"cron:{schedule_id}:manual:{uuid4().hex[:12]}"
        elif row["next_check_at"]:
            event_id = f"cron:{schedule_id}:{row['next_check_at']}"
        else:
            event_id = f"cron:{schedule_id}:wake:{next_wake}"
        prompt = str(row["step_prompt"])
        target = reply_target or ReplyTarget(kind=ReplyKind.CRON_NOTIFY)
    else:
        event_id = f"watch:{watch_id}:wake:{next_wake}"
        prompt = ingest_prompt
        target = reply_target or ReplyTarget(kind=ReplyKind.WEB_ONLY)
    existing = conn.execute(
        "SELECT 1 FROM ingress_events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if existing is not None:
        return None
    task = task_writer._insert_task_locked(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id=event_id,
            origin_call_id=None,
            thread_key=thread_key,
            kind=TaskKind.INGRESS,
            specialist=SpecialistId.MAIN,
            depth=0,
            prompt=prompt,
            reply_target=target,
        ),
        now,
        session_id=sid,
    )
    conn.execute(
        "UPDATE tasks SET watch_id = ?, plan_taint = ? WHERE task_id = ?",
        (watch_id, int(planning), task.task_id),
    )
    task = replace(task, watch_id=watch_id, plan_taint=planning)
    conn.execute(
        "INSERT INTO ingress_events("
        "event_id, source, thread_key, task_id, received_at"
        ") VALUES (?, 'cron', ?, ?, ?)",
        (event_id, thread_key, task.task_id, now),
    )
    task_writer._bind_active_thread_locked(
        thread_key,
        task.task_id,
        now,
        source="cron",
        focus_specialist="main",
    )
    lease_exp = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
    claimed_state = "active" if manual_terminal else gate.snap.state
    next_check: str | None = None
    if schedule_id and spec.get("kind") != "once" and not manual_terminal:
        next_check = row["next_check_at"]
    receipt_sql = ""
    receipt_params: list[Any] = []
    try:
        prev_receipt = json.loads(str(row["last_receipt_json"] or "{}"))
    except ValueError:
        prev_receipt = {}
    if not isinstance(prev_receipt, dict):
        prev_receipt = {}
    if manual_terminal:
        prev_receipt["_manual_prev_state"] = state
        prev_receipt["_manual_prev_fails"] = int(
            row["consecutive_failures"] or 0
        )
        prev_receipt["_manual_lease_task_id"] = task.task_id
        receipt_sql = ", last_receipt_json = ?"
        receipt_params.append(json.dumps(prev_receipt, ensure_ascii=False))
    elif "_manual_prev_state" in prev_receipt:
        # A fresh scheduled wake starts a new episode: drop any stale marker.
        for key in (
            "_manual_prev_state",
            "_manual_prev_fails",
            "_manual_lease_task_id",
        ):
            prev_receipt.pop(key, None)
        receipt_sql = ", last_receipt_json = ?"
        receipt_params.append(json.dumps(prev_receipt, ensure_ascii=False))
    conn.execute(
        "UPDATE watches SET state = ?, next_check_at = ?, "
        "lease_task_id = ?, lease_until = ?, dirty = 0, "
        "wake_reason_json = '[]', wake_count = ?, last_run_at = ?, "
        f"updated_at = ?{receipt_sql} WHERE watch_id = ?",
        (
            claimed_state,
            next_check,
            task.task_id,
            lease_exp,
            next_wake,
            now if schedule_id else row["last_run_at"],
            now,
            *receipt_params,
            watch_id,
        ),
    )
    return task


def rollback_watch_wake(
    conn: sqlite3.Connection,
    watch_id: str,
    task_id: str,
    *,
    state: str,
    next_check_at: str | None,
) -> None:
    """Undo a claimed wake when pre-launch envelope delivery fails."""
    conn.execute(
        "UPDATE tasks SET status = 'failed', "
        "waiting_approval_json = '', updated_at = ? "
        "WHERE task_id = ? AND status = 'queued'",
        (utc_now(), task_id),
    )
    conn.execute(
        "UPDATE threads SET active_task_id = NULL WHERE active_task_id = ?",
        (task_id,),
    )
    row = conn.execute(
        "SELECT lease_task_id, last_receipt_json FROM watches WHERE watch_id = ?",
        (watch_id,),
    ).fetchone()
    lease = (
        "running"
        if row is not None and row["lease_task_id"] == task_id
        else "none"
    )
    restore_state: str | None = None
    restore_fails: int | None = None
    cleaned_receipt: str | None = None
    if lease == "running" and row is not None:
        try:
            rec = json.loads(str(row["last_receipt_json"] or "{}"))
        except ValueError:
            rec = {}
        if (
            isinstance(rec, dict)
            and rec.get("_manual_lease_task_id") == task_id
        ):
            prev_state = str(rec.get("_manual_prev_state") or "")
            if prev_state in ("paused", "done", "failed"):
                restore_state = prev_state
                next_check_at = None
                restore_fails = int(rec.get("_manual_prev_fails") or 0)
            for k in (
                "_manual_prev_state",
                "_manual_prev_fails",
                "_manual_lease_task_id",
            ):
                rec.pop(k, None)
            cleaned_receipt = json.dumps(rec, ensure_ascii=False)
    if restore_state is None:
        tr = step_watch(
            WatchSnapshot(state=state, lease=lease), "rollback_wake"
        )
        restore_state = tr.snap.state
    extra = ""
    params: list[Any] = [restore_state, next_check_at, utc_now()]
    if restore_fails is not None:
        extra += ", consecutive_failures = ?"
        params.append(restore_fails)
    if cleaned_receipt is not None:
        extra += ", last_receipt_json = ?"
        params.append(cleaned_receipt)
    params.extend([watch_id, task_id])
    conn.execute(
        "UPDATE watches SET state = ?, next_check_at = ?, "
        "lease_task_id = NULL, lease_until = NULL, "
        f"wake_count = MAX(0, wake_count - 1), updated_at = ?{extra} "
        "WHERE watch_id = ? AND lease_task_id = ?",
        tuple(params),
    )
