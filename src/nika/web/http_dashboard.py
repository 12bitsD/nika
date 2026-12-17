"""Studio Dashboard API: read-only aggregates, shared memory, budget edits."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import threading
import time
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.config import write_daily_warn_usd
from nika.im.webhook_ingress import _parse_json_object, _read_bounded_body
from nika.memory.memory_prefix import _resolve_contained_file
from nika.proc import run_bounded_process
from nika.redaction import _SECRET_PATTERNS as _SECRET_PATTERNS
from nika.redaction import redact_secrets as redact_secrets
from nika.storage import watch_store
from nika.storage.ledger_records import truncate_thread_title
from nika.watch.watches import watch_wire_dict

from .http_auth import _require_web_auth
from .http_errors import (
    CACHE_NO_CACHE,
    ERR_INVALID_JSON,
    ERR_PAYLOAD_TOO_LARGE,
)
from .http_model_api import _resolve_model_router

if TYPE_CHECKING:
    import sqlite3

    from .http_app import HttpDaemonDeps

DASHBOARD_SPECIALISTS = ("main", "coder", "top_talent", "doc_research", "eval")
SPEC_IN = ", ".join(f"'{s}'" for s in DASHBOARD_SPECIALISTS)
_ALL_TASK_STATUSES = (
    "'done','running','need_decision','queued','blocked','interrupted','failed'"
)

SQL_USAGE_DAILY = (
    "SELECT day_utc, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
    "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
    "COALESCE(SUM(cached_tokens), 0) AS cached_tokens, "
    "COALESCE(SUM(est_cost_usd), 0.0) AS est_cost_usd "
    "FROM usage_stats WHERE day_utc >= ? "
    "GROUP BY day_utc ORDER BY day_utc ASC"
)
SQL_USAGE_BY_SPECIALIST = (
    "SELECT specialist, day_utc, "
    "COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens, "
    "COALESCE(SUM(input_tokens), 0) AS input_tokens, "
    "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
    "COALESCE(SUM(est_cost_usd), 0.0) AS est_cost_usd "
    "FROM usage_stats WHERE day_utc >= ? "
    "GROUP BY specialist, day_utc ORDER BY day_utc ASC"
)
SQL_TASK_COUNTS_BY_SPECIALIST = (
    "SELECT specialist, status, COUNT(*) AS n FROM tasks "
    f"WHERE specialist IN ({SPEC_IN}) AND kind != 'consult' "
    "GROUP BY specialist, status"
)
SQL_TASK_COUNTS_EXTRA_SPECIALISTS = (
    "SELECT specialist, status, COUNT(*) AS n FROM tasks "
    f"WHERE specialist NOT IN ({SPEC_IN}) AND kind != 'consult' "
    "GROUP BY specialist, status"
)
SQL_RECENT_TASKS_MULTI = (
    "SELECT task_id, thread_key, title, status, specialist, created_at, "
    "updated_at, watch_id FROM ("
    "SELECT task_id, thread_key, substr(prompt, 1, 1024) AS title, status, "
    "specialist, created_at, updated_at, watch_id, "
    "ROW_NUMBER() OVER (PARTITION BY specialist "
    "ORDER BY created_at DESC, rowid DESC) AS rn FROM tasks "
    "WHERE kind != 'consult' AND specialist IN ({marks})"
    ") WHERE rn <= 6 ORDER BY specialist, created_at DESC"
)
SQL_TASK_STATUS_OVERVIEW = (
    "SELECT status, COUNT(*) AS n FROM tasks "
    f"WHERE status IN ({_ALL_TASK_STATUSES}) AND kind != 'consult' "
    "GROUP BY status"
)
SQL_WATCH_COUNTS = "SELECT state, COUNT(*) AS n FROM watches GROUP BY state"
SQL_RECENT_TASKS = (
    "SELECT task_id, thread_key, substr(prompt, 1, 1024) AS title, status, "
    "specialist, created_at, updated_at, watch_id FROM tasks "
    "WHERE specialist = ? AND kind != 'consult' "
    "ORDER BY created_at DESC, rowid DESC LIMIT 6"
)

_MEMORY_FILE_CAP = 32 * 1024
_TOPICS_CAP = 30
_ACTIVE_WATCH_STATES = frozenset(
    {"active", "sleeping", "waiting_event", "planning"}
)


def _read_capped_with_flag(path: Path | None) -> tuple[str, bool]:
    if path is None:
        return "", False
    try:
        if path.stat().st_nlink > 1:
            return "", False
        with path.open("rb") as fh:
            raw = fh.read(_MEMORY_FILE_CAP + 1)
    except OSError:
        return "", False
    truncated = len(raw) > _MEMORY_FILE_CAP
    text = redact_secrets(
        raw[:_MEMORY_FILE_CAP].decode("utf-8", errors="replace")
    )
    return text, truncated


def _read_capped(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        if path.stat().st_nlink > 1:
            return ""
        with path.open("rb") as fh:
            raw = fh.read(_MEMORY_FILE_CAP)
    except OSError:
        return ""
    return redact_secrets(raw.decode("utf-8", errors="replace"))


def _topic_title(slug: str, content: str) -> str:
    for line in content.splitlines()[:10]:
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()[:120] or slug
    return slug


def _resolve_memory_root(deps: HttpDaemonDeps) -> Path | None:
    if deps.memory_dir is not None:
        return deps.memory_dir.expanduser()
    sched_mem = getattr(
        getattr(deps.scheduler, "_deps", None), "memory_dir", None
    )
    if sched_mem is not None:
        return Path(sched_mem).expanduser()
    return Path.home() / ".nika" / "memory"


def _read_skill_proposals(root: Path) -> list[dict[str, Any]]:
    from nika.skills.skill_proposals import list_proposals, normalize_record

    path = _resolve_contained_file(root, root / "proposals" / "skills.json")
    if path is None or not path.is_file():
        return []
    repo_root = Path(__file__).resolve().parents[3]
    if not (repo_root / "skills").is_dir():
        return [normalize_record(x) for x in list_proposals(root)]
    return list_proposals(root, repo_root=repo_root)


def _collect_memory_dir(
    root: Path, subdir: str, kind: str
) -> tuple[list[dict[str, Any]], int]:
    folder = root / subdir
    entries: list[tuple[float, str, Path]] = []
    if folder.is_symlink() or not folder.is_dir():
        return [], 0
    try:
        candidates = sorted(folder.iterdir())
    except OSError:
        return [], 0
    for cand in candidates:
        if cand.suffix.lower() != ".md" or cand.name.startswith("."):
            continue
        resolved = _resolve_contained_file(root, cand)
        if resolved is None or not resolved.is_file():
            continue
        try:
            st = resolved.stat()
        except OSError:
            continue
        if st.st_nlink > 1:
            continue
        entries.append((st.st_mtime, cand.stem, resolved))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    items: list[dict[str, Any]] = []
    for mtime, slug, resolved in entries[:_TOPICS_CAP]:
        content = _read_capped(resolved)
        stripped_lines = content.strip().splitlines()
        first = stripped_lines[0].strip() if stripped_lines else ""
        redirect = (
            first.split(":", 1)[1].strip()
            if first.lower().startswith("redirect:")
            else ""
        )
        items.append(
            {
                "slug": slug,
                "kind": kind,
                "title": _topic_title(slug, content),
                "content": content,
                "redirect": redirect,
                "updated_at": datetime.fromtimestamp(mtime, tz=UTC).isoformat(),
            }
        )
    return items, len(entries)


_MEMORY_CACHE_MAX = 8
_MEMORY_FILES_CACHE: dict[str, tuple[Any, dict[str, Any]]] = {}
_MEMORY_CACHE_LOCK = threading.Lock()


def _stat_sig(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode)


def _dir_md_sig(folder: Path) -> tuple[Any, ...]:
    folder_sig = _stat_sig(folder)
    if folder_sig is None or folder.is_symlink() or not folder.is_dir():
        return (folder_sig, ())
    items: list[tuple[Any, ...]] = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or not name.lower().endswith(".md"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                items.append(
                    (
                        entry.name,
                        st.st_mtime_ns,
                        st.st_size,
                        st.st_ino,
                        st.st_mode,
                    )
                )
    except OSError:
        return (folder_sig, ())
    return (folder_sig, tuple(sorted(items)))


def _memory_signature(root: Path) -> Any:
    if root.is_symlink() or not root.is_dir():
        return None
    return (
        _stat_sig(root),
        _stat_sig(root / "MEMORY.md"),
        _stat_sig(root / "log.md"),
        _stat_sig(root / "proposals" / "skills.json"),
        _dir_md_sig(root / "domains"),
        _dir_md_sig(root / "topics"),
    )


def _read_memory_files(root: Path) -> dict[str, Any]:
    signature = _memory_signature(root)
    if signature is None:
        return {
            "global_memory": "",
            "activity_log": "",
            "topics": [],
            "domains": [],
            "skill_proposals": [],
            "skill_proposal_count": 0,
            "global_truncated": False,
            "topics_truncated": False,
            "total_topics": 0,
        }
    cache_key = str(root)
    with _MEMORY_CACHE_LOCK:
        cached = _MEMORY_FILES_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    payload = _read_memory_files_uncached(root)
    with _MEMORY_CACHE_LOCK:
        if len(_MEMORY_FILES_CACHE) >= _MEMORY_CACHE_MAX:
            _MEMORY_FILES_CACHE.pop(next(iter(_MEMORY_FILES_CACHE)))
        _MEMORY_FILES_CACHE[cache_key] = (signature, payload)
    return payload


def _read_memory_files_uncached(root: Path) -> dict[str, Any]:
    global_md, global_truncated = _read_capped_with_flag(
        _resolve_contained_file(root, root / "MEMORY.md")
    )
    log_md = _read_capped(_resolve_contained_file(root, root / "log.md"))
    domains, _ = _collect_memory_dir(root, "domains", "domain")
    topics, total_topics = _collect_memory_dir(root, "topics", "topic")
    proposals = _read_skill_proposals(root)
    return {
        "global_memory": global_md,
        "activity_log": log_md,
        "topics": topics,
        "domains": domains,
        "skill_proposals": proposals,
        "skill_proposal_count": len(proposals),
        "global_truncated": global_truncated,
        "topics_truncated": total_topics > _TOPICS_CAP,
        "total_topics": total_topics,
    }


async def _load_memory_payload(deps: HttpDaemonDeps) -> dict[str, Any]:
    root = _resolve_memory_root(deps)
    memory_files = (
        await asyncio.to_thread(_read_memory_files, root)
        if root is not None
        else _read_memory_files(Path("__nonexistent_memory_root__"))
    )
    commits = await _read_memory_commits(root) if root is not None else []
    return {**memory_files, "commits": commits}


async def _read_usage_offloop(ledger: Any, fn: Any) -> Any:
    """Run read-only usage SQL through the ledger's dedicated WAL reader."""
    return await ledger.read_usage_offloop(fn)


async def _read_memory_commits(root: Path) -> list[dict[str, str]]:
    git_dir = root / ".git"
    if git_dir.is_symlink() or not git_dir.exists():
        return []
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(root),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    res = await run_bounded_process(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.hooksPath=/dev/null",
            "log",
            "-n",
            "15",
            "--date=short",
            "--pretty=format:%h%x09%ad%x09%s",
        ],
        env=env,
        max_seconds=5.0,
        max_output_bytes=16 * 1024,
    )
    if res.returncode != 0:
        return []
    commits: list[dict[str, str]] = []
    for line in res.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        sha, date, subject = parts
        commits.append(
            {
                "hash": sha[:12],
                "date": date[:10],
                "subject": redact_secrets(subject)[:200],
            }
        )
    return commits


def _empty_spec_stats() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "est_cost_usd": 0.0,
        "tasks_done": 0,
        "tasks_running": 0,
        "tasks_failed": 0,
        "tasks_total": 0,
        "daily": {},
        "recent_tasks": [],
    }


def _usage_daily_series(
    conn: sqlite3.Connection,
    days: int,
    today: str,
    by_day: dict[str, Any] | None = None,
    tz_offset_min: int = 0,
) -> list[dict[str, Any]]:
    if by_day is None:
        end_d = date.fromisoformat(today)
        start_d = end_d - timedelta(days=days - 1)
        start_utc, end_utc = _local_bounds_utc(start_d, end_d, tz_offset_min)
        day_expr = _usage_day_expr(tz_offset_min)
        day_rows = conn.execute(
            f"SELECT {day_expr} AS day, "
            "COALESCE(SUM(input_tokens), 0) AS input_tokens, "
            "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
            "COALESCE(SUM(cached_tokens), 0) AS cached_tokens, "
            "COALESCE(SUM(est_cost_usd), 0.0) AS est_cost_usd "
            "FROM usage_stats u WHERE u.created_at >= ? AND u.created_at < ? "
            "GROUP BY day ORDER BY day ASC",
            (start_utc, end_utc),
        ).fetchall()
        by_day = {str(r["day"]): r for r in day_rows}
    usage_daily: list[dict[str, Any]] = []
    for offset in range(days - 1, -1, -1):
        day = (
            datetime.fromisoformat(today).replace(tzinfo=UTC)
            - timedelta(days=offset)
        ).strftime("%Y-%m-%d")
        r = by_day.get(day)
        usage_daily.append(
            {
                "day": day,
                "input_tokens": int(r["input_tokens"]) if r is not None else 0,
                "output_tokens": int(r["output_tokens"])
                if r is not None
                else 0,
                "cached_tokens": int(r["cached_tokens"])
                if r is not None
                else 0,
                "est_cost_usd": (
                    round(float(r["est_cost_usd"]), 6) if r is not None else 0.0
                ),
            }
        )
    return usage_daily


def _build_dashboard_payload(
    conn: sqlite3.Connection, days: int, today: str, start_day: str
) -> dict[str, Any]:
    day_rows = conn.execute(SQL_USAGE_DAILY, (start_day,)).fetchall()
    by_day = {str(r["day_utc"]): r for r in day_rows}
    usage_daily = _usage_daily_series(conn, days, today, by_day)
    period_tokens = sum(
        d["input_tokens"] + d["output_tokens"] for d in usage_daily
    )
    period_cost = sum(d["est_cost_usd"] for d in usage_daily)
    today_row = by_day.get(today)

    specs: dict[str, dict[str, Any]] = {
        name: _empty_spec_stats() for name in DASHBOARD_SPECIALISTS
    }
    extra_names: list[str] = []

    def _ensure_spec(raw_name: Any) -> dict[str, Any] | None:
        name = str(raw_name or "").strip()
        if not name:
            return None
        spec = specs.get(name)
        if spec is None:
            spec = _empty_spec_stats()
            specs[name] = spec
            extra_names.append(name)
        return spec

    for r in conn.execute(SQL_USAGE_BY_SPECIALIST, (start_day,)).fetchall():
        spec = _ensure_spec(r["specialist"])
        if spec is None:
            continue
        spec["input_tokens"] += int(r["input_tokens"])
        spec["output_tokens"] += int(r["output_tokens"])
        spec["est_cost_usd"] += float(r["est_cost_usd"])
        spec["daily"][str(r["day_utc"])] = int(r["tokens"])
    task_spec_rows = list(
        conn.execute(SQL_TASK_COUNTS_BY_SPECIALIST).fetchall()
    ) + list(conn.execute(SQL_TASK_COUNTS_EXTRA_SPECIALISTS).fetchall())
    for r in task_spec_rows:
        spec = _ensure_spec(r["specialist"])
        if spec is None:
            continue
        status = str(r["status"])
        count = int(r["n"])
        spec["tasks_total"] += count
        if status == "done":
            spec["tasks_done"] = count
        elif status == "running":
            spec["tasks_running"] = count
        elif status == "failed":
            spec["tasks_failed"] = count
    extra_names.sort(
        key=lambda n: (
            specs[n]["input_tokens"] + specs[n]["output_tokens"],
            specs[n]["tasks_total"],
            n,
        ),
        reverse=True,
    )
    extra_recent: dict[str, list[sqlite3.Row]] = {n: [] for n in extra_names}
    if extra_names:
        marks = ", ".join("?" for _ in extra_names)
        multi_sql = SQL_RECENT_TASKS_MULTI.format(marks=marks)
        for row in conn.execute(multi_sql, extra_names).fetchall():
            extra_recent.setdefault(str(row["specialist"]), []).append(row)
    day_keys = [d["day"] for d in usage_daily]
    specialists_out: list[dict[str, Any]] = []
    for name in (*DASHBOARD_SPECIALISTS, *extra_names):
        spec = specs[name]
        if name in DASHBOARD_SPECIALISTS:
            rows = conn.execute(SQL_RECENT_TASKS, (name,)).fetchall()
        else:
            rows = extra_recent.get(name, [])
        recent = [
            {
                "task_id": str(t["task_id"]),
                "thread_key": str(t["thread_key"]),
                "title": truncate_thread_title(
                    redact_secrets(str(t["title"] or "")), limit=80
                ),
                "status": str(t["status"]),
                "specialist": name,
                "created_at": str(t["created_at"]),
                "updated_at": str(t["updated_at"] or t["created_at"]),
                "watch_id": str(t["watch_id"]) if t["watch_id"] else None,
            }
            for t in rows
        ]
        specialists_out.append(
            {
                "specialist": name,
                "input_tokens": spec["input_tokens"],
                "output_tokens": spec["output_tokens"],
                "est_cost_usd": round(spec["est_cost_usd"], 6),
                "tasks_done": spec["tasks_done"],
                "tasks_running": spec["tasks_running"],
                "tasks_failed": spec["tasks_failed"],
                "tasks_total": spec["tasks_total"],
                "daily_tokens": [spec["daily"].get(day, 0) for day in day_keys],
                "recent_tasks": recent,
            }
        )

    status_counts = {
        str(r["status"]): int(r["n"])
        for r in conn.execute(SQL_TASK_STATUS_OVERVIEW).fetchall()
    }
    active_watches = 0
    watch_states: dict[str, int] = {}
    for r in conn.execute(SQL_WATCH_COUNTS).fetchall():
        st = str(r["state"])
        cnt = int(r["n"])
        watch_states[st] = cnt
        if st in _ACTIVE_WATCH_STATES:
            active_watches += cnt
    overview = {
        "active_watches": active_watches,
        "pending_decisions": status_counts.get("need_decision", 0),
        "running_tasks": status_counts.get("running", 0),
        "today_input_tokens": (
            int(today_row["input_tokens"]) if today_row is not None else 0
        ),
        "today_output_tokens": (
            int(today_row["output_tokens"]) if today_row is not None else 0
        ),
        "today_cost_usd": (
            round(float(today_row["est_cost_usd"]), 6)
            if today_row is not None
            else 0.0
        ),
        "period_tokens": period_tokens,
        "period_cost_usd": round(period_cost, 6),
        "completed_tasks": status_counts.get("done", 0),
        "total_tasks": sum(status_counts.values()),
        "watch_states": watch_states,
    }
    now_utc = datetime.now(UTC)
    bj_date = (now_utc + timedelta(hours=8)).strftime("%Y-%m-%d")
    min_day = (now_utc - timedelta(days=2)).strftime("%Y-%m-%d")
    bj_row = conn.execute(
        "SELECT COALESCE(SUM(input_tokens), 0) AS inp, "
        "COALESCE(SUM(output_tokens), 0) AS outp, "
        "COALESCE(SUM(est_cost_usd), 0.0) AS cost "
        "FROM usage_stats WHERE day_utc >= ? "
        "AND date(substr(created_at, 1, 19) || 'Z', '+8 hours') = ?",
        (min_day, bj_date),
    ).fetchone()
    overview["today_bj_date"] = bj_date
    overview["today_bj_input_tokens"] = int(bj_row["inp"] or 0)
    overview["today_bj_output_tokens"] = int(bj_row["outp"] or 0)
    overview["today_bj_cost_usd"] = round(float(bj_row["cost"] or 0.0), 6)

    groups = [
        {"group_id": str(g["group_id"]), "name": str(g["name"])}
        for g in conn.execute(
            "SELECT group_id, name FROM thread_groups "
            "ORDER BY sort_order DESC, created_at ASC LIMIT 100"
        ).fetchall()
    ]
    attention_tasks = []
    for t in conn.execute(
        "SELECT t.task_id, t.thread_key, t.prompt, t.status, t.specialist, "
        "t.created_at, t.updated_at, t.waiting_approval_json, "
        "COALESCE(th.custom_title, '') AS thread_title "
        "FROM tasks t JOIN threads th ON th.thread_key = t.thread_key "
        "WHERE t.kind != 'consult' "
        "AND t.status IN ('need_decision', 'running', 'queued') "
        "AND th.archived_at IS NULL AND th.purged_at IS NULL "
        "ORDER BY t.created_at DESC, t.rowid DESC LIMIT 8"
    ).fetchall():
        waiting_brief = ""
        raw_wait = str(t["waiting_approval_json"] or "")
        if raw_wait:
            try:
                snap = json.loads(raw_wait)
                items = snap.get("items") if isinstance(snap, dict) else None
                if isinstance(items, list) and items:
                    waiting_brief = truncate_thread_title(
                        redact_secrets(str(items[0])), limit=80
                    )
            except ValueError:
                waiting_brief = ""
        attention_tasks.append(
            {
                "task_id": str(t["task_id"]),
                "thread_key": str(t["thread_key"]),
                "title": truncate_thread_title(
                    redact_secrets(str(t["prompt"] or "")), limit=80
                ),
                "thread_title": redact_secrets(str(t["thread_title"] or "")),
                "status": str(t["status"]),
                "specialist": str(t["specialist"]),
                "created_at": str(t["created_at"]),
                "updated_at": str(t["updated_at"] or t["created_at"]),
                "waiting_brief": waiting_brief,
            }
        )
    upcoming = [
        {
            "watch_id": str(w["watch_id"]),
            "owner_thread_key": str(w["owner_thread_key"]),
            "name": redact_secrets(str(w["name"])),
            "kind": "schedule" if w["schedule_id"] else "watch",
            "state": str(w["state"]),
            "next_check_at": str(w["next_check_at"]),
            "target_source": str(w["target_source"] or "web"),
        }
        for w in conn.execute(
            "SELECT watch_id, owner_thread_key, name, schedule_id, state, "
            "next_check_at, target_source FROM watches "
            "WHERE next_check_at IS NOT NULL "
            "AND state IN ('sleeping', 'active', 'waiting_event', 'planning') "
            "ORDER BY next_check_at ASC LIMIT 5"
        ).fetchall()
    ]
    overview["attention_tasks"] = attention_tasks
    overview["upcoming_wakes"] = upcoming
    return {
        "days": days,
        "overview": overview,
        "usage_daily": usage_daily,
        "specialists": specialists_out,
        "groups": groups,
    }


def _parse_iso_ts(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_tz_offset(raw: str | None) -> int:
    if raw is None or str(raw).strip() == "":
        return 480
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError("invalid tz_offset_min") from exc
    if val < -840 or val > 840:
        raise ValueError("invalid tz_offset_min")
    return val


def _local_bounds_utc(
    start_day: date, end_day: date, tz_offset_min: int
) -> tuple[str, str]:
    start_dt = datetime(
        start_day.year, start_day.month, start_day.day, tzinfo=UTC
    ) - timedelta(minutes=tz_offset_min)
    end_dt = (
        datetime(end_day.year, end_day.month, end_day.day, tzinfo=UTC)
        - timedelta(minutes=tz_offset_min)
        + timedelta(days=1)
    )
    return (
        start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
        end_dt.strftime("%Y-%m-%dT%H:%M:%S"),
    )


def _csv_list(raw: str | None, *, max_items: int = 50) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in str(raw).split(","):
        item = part.strip()[:200]
        if item and item not in seen:
            seen.add(item)
            out.append(item)
            if len(out) >= max_items:
                break
    return out


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 1)
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac
    return round(val, 1)


def _new_stat_bucket() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "uncached_input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "total_tokens": 0,
        "est_cost_usd": 0.0,
        "calls": 0,
        "error_calls": 0,
        "_ttfts": [],
        "_latencies": [],
    }


def _accum_bucket(
    bucket: dict[str, Any], row: sqlite3.Row | dict[str, Any]
) -> None:
    inp = max(0, int(row["input_tokens"] or 0))
    outp = max(0, int(row["output_tokens"] or 0))
    cached = max(0, int(row["cached_tokens"] or 0))
    bucket["input_tokens"] += inp
    bucket["uncached_input_tokens"] += max(0, inp - cached)
    bucket["output_tokens"] += outp
    bucket["cached_tokens"] += cached
    bucket["total_tokens"] += inp + outp
    bucket["est_cost_usd"] += max(0.0, float(row["est_cost_usd"] or 0.0))
    if str(row["status"] or "success") == "error":
        bucket["error_calls"] += 1
    else:
        bucket["calls"] += 1
    ttft = float(row["ttft_ms"] or 0.0)
    lat = float(row["latency_ms"] or 0.0)
    if ttft > 0:
        bucket["_ttfts"].append(ttft)
    if lat > 0:
        bucket["_latencies"].append(lat)


def _bounded_sample(vals: list[float], cap: int = 2048) -> list[float]:
    if len(vals) <= cap:
        return sorted(vals)
    step = len(vals) / cap
    return sorted(vals[int(i * step)] for i in range(cap))


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    ttfts = _bounded_sample(bucket.pop("_ttfts", []))
    lats = _bounded_sample(bucket.pop("_latencies", []))
    total_calls = bucket["calls"] + bucket["error_calls"]
    inp = bucket["input_tokens"]
    cached = bucket["cached_tokens"]
    return {
        **bucket,
        "est_cost_usd": round(bucket["est_cost_usd"], 6),
        "total_calls": total_calls,
        "error_rate": (
            round(bucket["error_calls"] / total_calls, 4)
            if total_calls > 0
            else 0.0
        ),
        "cache_hit_rate": (
            round(min(1.0, max(0.0, cached / inp)), 4) if inp > 0 else None
        ),
        "ttft_p50": _percentile(ttfts, 0.50),
        "ttft_p95": _percentile(ttfts, 0.95),
        "latency_p50": _percentile(lats, 0.50),
        "latency_p95": _percentile(lats, 0.95),
    }


def _redacted_title(raw: Any, *, limit: int = 80) -> str:
    return truncate_thread_title(
        redact_secrets(" ".join(str(raw or "").split())), limit=limit
    )


def _live_model_router(deps: HttpDaemonDeps) -> Any | None:
    """Resolve the live RoutingModelProvider (supports post-SIGHUP swaps)."""
    raw = deps.model_router
    router = raw() if callable(raw) else raw
    if router is not None and hasattr(router, "describe_models"):
        return router
    sched_deps = getattr(deps.scheduler, "_deps", None)
    fallback = getattr(sched_deps, "provider", None) if sched_deps else None
    if fallback is not None and hasattr(fallback, "describe_models"):
        return fallback
    return None


_BUDGET_JSON_MAX_BYTES = 4096
_MAX_DAILY_WARN_USD = 100_000.0
_BUDGET_ERROR = "daily_warn_usd must be a finite number in [0, 100000]"


def _parse_daily_warn_usd(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(_BUDGET_ERROR)
    value = float(raw)
    if not math.isfinite(value) or value < 0.0 or value > _MAX_DAILY_WARN_USD:
        raise ValueError(_BUDGET_ERROR)
    return value


def _budget_config_path(deps: HttpDaemonDeps) -> Path | None:
    """config.toml the daemon actually loaded (never guessed from env)."""
    explicit = deps.config_path
    if isinstance(explicit, (str, Path)) and str(explicit).strip():
        return Path(explicit).expanduser()
    router = _live_model_router(deps)
    home = getattr(router, "home_dir", None) if router is not None else None
    if home is None and deps.scheduler is not None:
        sched_deps = getattr(deps.scheduler, "_deps", None)
        cfg = getattr(sched_deps, "config", None)
        home = getattr(getattr(cfg, "runtime", None), "home_dir", None)
    if not isinstance(home, (str, Path)) or not str(home).strip():
        return None
    return Path(home).expanduser() / "config.toml"


def _resolve_daily_warn_usd(deps: HttpDaemonDeps) -> float:
    router = _live_model_router(deps)
    warn = getattr(router, "_daily_warn_usd", None)
    if warn is None and deps.scheduler is not None:
        sched_deps = getattr(deps.scheduler, "_deps", None)
        cfg = getattr(sched_deps, "config", None)
        warn = getattr(getattr(cfg, "budget", None), "daily_warn_usd", None)
    try:
        val = float(warn) if warn is not None else 10.0
    except (TypeError, ValueError):
        return 10.0
    return max(0.0, val)


def _waiting_brief(raw_wait: str) -> str:
    if not raw_wait:
        return ""
    try:
        snap = json.loads(raw_wait)
    except ValueError:
        return ""
    items = snap.get("items") if isinstance(snap, dict) else None
    if isinstance(items, list) and items:
        return _redacted_title(items[0], limit=80)
    return ""


def _build_summary_payload(
    conn: sqlite3.Connection,
    *,
    now_utc: datetime,
    tz_offset_min: int,
    daily_warn_usd: float,
) -> dict[str, Any]:
    local_today = (now_utc + timedelta(minutes=tz_offset_min)).date()
    day_start, day_end = _local_bounds_utc(
        local_today, local_today, tz_offset_min
    )
    t_row = conn.execute(
        "SELECT COALESCE(SUM(input_tokens), 0) AS inp, "
        "COALESCE(SUM(output_tokens), 0) AS outp, "
        "COALESCE(SUM(cached_tokens), 0) AS cached, "
        "COALESCE(SUM(est_cost_usd), 0.0) AS cost, "
        "COALESCE(SUM(CASE WHEN status != 'error' THEN 1 ELSE 0 END), 0) "
        "AS calls, "
        "COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) "
        "AS error_calls "
        "FROM usage_stats WHERE created_at >= ? AND created_at < ?",
        (day_start, day_end),
    ).fetchone()
    inp = int(t_row["inp"] or 0)
    outp = int(t_row["outp"] or 0)
    cached = int(t_row["cached"] or 0)
    cost = round(float(t_row["cost"] or 0.0), 6)
    today = {
        "date": local_today.isoformat(),
        "tz_offset_min": tz_offset_min,
        "input_tokens": inp,
        "output_tokens": outp,
        "cached_tokens": cached,
        "total_tokens": inp + outp,
        "est_cost_usd": cost,
        "calls": int(t_row["calls"] or 0),
        "error_calls": int(t_row["error_calls"] or 0),
    }
    ratio = round(cost / daily_warn_usd, 4) if daily_warn_usd > 0 else 0.0
    budget = {
        "daily_warn_usd": round(daily_warn_usd, 6),
        "today_cost_usd": cost,
        "remaining_usd": round(max(0.0, daily_warn_usd - cost), 6),
        "ratio": ratio,
        "exceeded": bool(daily_warn_usd > 0 and cost >= daily_warn_usd),
    }

    cutoff_24h = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")
    need_decision: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    open_rows = conn.execute(
        "SELECT t.task_id, t.thread_key, t.specialist, "
        "substr(t.prompt, 1, 1024) AS prompt, t.status, t.created_at, "
        "t.updated_at, t.waiting_approval_json, "
        "COALESCE(th.custom_title, '') AS thread_title "
        "FROM tasks t LEFT JOIN threads th ON th.thread_key = t.thread_key "
        "WHERE t.kind != 'consult' "
        "AND t.status IN ('need_decision', 'running', 'queued') "
        "ORDER BY t.updated_at ASC, t.rowid ASC LIMIT 100"
    ).fetchall()
    for r in open_rows:
        ref_raw = (
            r["updated_at"]
            if r["status"] == "need_decision"
            else r["created_at"]
        )
        ref_ts = _parse_iso_ts(ref_raw)
        elapsed = (
            max(0, int((now_utc - ref_ts).total_seconds()))
            if ref_ts is not None
            else 0
        )
        item: dict[str, Any] = {
            "task_id": str(r["task_id"]),
            "thread_key": str(r["thread_key"]),
            "specialist": str(r["specialist"]),
            "status": str(r["status"]),
            "title": _redacted_title(r["prompt"], limit=80),
            "thread_title": redact_secrets(str(r["thread_title"] or "")),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"] or r["created_at"]),
        }
        if r["status"] == "need_decision":
            item["waiting_seconds"] = elapsed
            item["waiting_brief"] = _waiting_brief(
                str(r["waiting_approval_json"] or "")
            )
            need_decision.append(item)
        else:
            item["elapsed_seconds"] = elapsed
            active.append(item)

    recent_failures: list[dict[str, Any]] = []
    fail_rows = conn.execute(
        "SELECT t.task_id, t.thread_key, t.specialist, "
        "substr(t.prompt, 1, 1024) AS prompt, t.status, t.created_at, "
        "t.updated_at, COALESCE(t.summary, '') AS summary, "
        "COALESCE(t.stop_reason, '') AS stop_reason "
        "FROM tasks t WHERE t.kind != 'consult' "
        "AND t.status IN ('failed', 'blocked', 'interrupted') "
        "AND t.updated_at >= ? "
        "ORDER BY t.updated_at DESC, t.rowid DESC LIMIT 50",
        (cutoff_24h,),
    ).fetchall()
    for r in fail_rows:
        recent_failures.append(
            {
                "task_id": str(r["task_id"]),
                "thread_key": str(r["thread_key"]),
                "specialist": str(r["specialist"]),
                "status": str(r["status"]),
                "title": _redacted_title(r["prompt"], limit=80),
                "error_summary": _redacted_title(
                    r["summary"] or r["stop_reason"] or r["status"],
                    limit=160,
                ),
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"] or r["created_at"]),
            }
        )

    abnormal_watches: list[dict[str, Any]] = []
    w_rows = conn.execute(
        "SELECT watch_id, schedule_id, name, state, consecutive_failures, "
        "wake_count, max_wakes, tokens_used, token_budget, last_receipt_json, "
        "updated_at FROM watches "
        "WHERE state IN ('failed', 'need_decision') "
        "OR consecutive_failures >= 2 "
        "ORDER BY updated_at DESC LIMIT 50"
    ).fetchall()
    for w in w_rows:
        wake_count = int(w["wake_count"] or 0)
        max_wakes = int(w["max_wakes"] or 0)
        tokens_used = int(w["tokens_used"] or 0)
        token_budget = int(w["token_budget"] or 0)
        receipt_status = ""
        try:
            receipt = json.loads(str(w["last_receipt_json"] or "{}"))
            if isinstance(receipt, dict):
                receipt_status = str(receipt.get("status") or "")
        except ValueError:
            receipt_status = ""
        abnormal_watches.append(
            {
                "watch_id": str(w["watch_id"]),
                "name": redact_secrets(str(w["name"] or "")),
                "kind": "schedule" if w["schedule_id"] else "watch",
                "state": str(w["state"]),
                "consecutive_failures": int(w["consecutive_failures"] or 0),
                "wake_count": wake_count,
                "max_wakes": max_wakes,
                "tokens_used": tokens_used,
                "token_budget": token_budget,
                "budget_exhausted": bool(
                    (max_wakes > 0 and wake_count >= max_wakes)
                    or (token_budget > 0 and tokens_used >= token_budget)
                ),
                "failure_summary": redact_secrets(receipt_status),
                "updated_at": str(w["updated_at"]),
            }
        )

    watches_summary = []
    for entry in watch_store.list_watches_enriched(conn):
        w = watch_wire_dict(entry["watch"])
        watches_summary.append(
            {
                **w,
                "lease_open": entry["lease_open"],
                "active_task_id": entry["active_task_id"],
                "recent_runs": entry["recent_runs"],
                "budget_exhausted": entry["budget_exhausted"],
                "failure_summary": entry["failure_summary"],
            }
        )
    return {
        "generated_at": now_utc.isoformat(),
        "today": today,
        "budget": budget,
        "action_queue": {
            "need_decision": need_decision,
            "recent_failures": recent_failures,
            "active": active,
        },
        "abnormal_watches": abnormal_watches,
        "watches": watches_summary,
        "usage_daily": _usage_daily_series(
            conn, 14, local_today.isoformat(), tz_offset_min=tz_offset_min
        ),
    }


_USAGE_CACHE: dict[str, tuple[float, Any, dict[str, Any]]] = {}
_USAGE_CACHE_LOCK = threading.Lock()
_USAGE_CACHE_TTL_SEC = 5.0


def _accum_group_row(bucket: dict[str, Any], row: Mapping[str, Any]) -> None:
    inp = max(0, int(row["input_tokens"] or 0))
    outp = max(0, int(row["output_tokens"] or 0))
    cached = max(0, int(row["cached_tokens"] or 0))
    bucket["input_tokens"] += inp
    bucket["uncached_input_tokens"] += max(0, inp - cached)
    bucket["output_tokens"] += outp
    bucket["cached_tokens"] += cached
    bucket["total_tokens"] += inp + outp
    bucket["est_cost_usd"] += max(0.0, float(row["est_cost_usd"] or 0.0))
    bucket["calls"] += max(0, int(row["ok_calls"] or 0))
    bucket["error_calls"] += max(0, int(row["err_calls"] or 0))


def _usage_day_expr(tz_offset_min: int) -> str:
    """Bucket usage_stats.created_at into the requester's local calendar day."""
    tz = int(tz_offset_min)
    return (
        f"COALESCE(substr(datetime(u.created_at, '{tz:+d} minutes'), 1, 10), "
        "NULLIF(u.day_local, ''), u.day_utc)"
    )


_USAGE_GROUP_SQL = (
    "SELECT u.model_id, u.provider_name, u.specialist, "
    "COALESCE(th.workspace, '') AS workspace, u.purpose, "
    "CASE WHEN u.thread_key != '' OR u.task_id != '' THEN 1 ELSE 0 END AS has_thread, "
    "SUM(u.input_tokens) AS input_tokens, "
    "SUM(u.output_tokens) AS output_tokens, "
    "SUM(u.cached_tokens) AS cached_tokens, "
    "SUM(u.est_cost_usd) AS est_cost_usd, "
    "SUM(CASE WHEN u.status = 'error' THEN 0 ELSE 1 END) AS ok_calls, "
    "SUM(CASE WHEN u.status = 'error' THEN 1 ELSE 0 END) AS err_calls "
    "FROM usage_stats u "
    "LEFT JOIN threads th ON th.thread_key = u.thread_key "
    "WHERE "
)

_USAGE_TIMING_SQL = (
    "SELECT u.model_id, u.provider_name, u.specialist, "
    "COALESCE(th.workspace, '') AS workspace, u.purpose, "
    "u.ttft_ms, u.latency_ms "
    "FROM usage_stats u "
    "LEFT JOIN threads th ON th.thread_key = u.thread_key "
    "WHERE (u.ttft_ms > 0 OR u.latency_ms > 0) AND "
)


def _query_usage_fast(
    conn: sqlite3.Connection, flt: dict[str, Any], group_by: list[str]
) -> dict[str, Any]:
    day_sql = _usage_day_expr(int(flt.get("tz_offset_min") or 0)) + " AS day, "
    group_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT "
            + day_sql
            + _USAGE_GROUP_SQL.removeprefix("SELECT ")
            + flt["where"]
            + " GROUP BY day, u.model_id, u.provider_name, u.specialist, "
            "workspace, u.purpose, has_thread",
            flt["params"],
        ).fetchall()
    ]
    timing_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT "
            + day_sql
            + _USAGE_TIMING_SQL.removeprefix("SELECT ")
            + flt["where"],
            flt["params"],
        ).fetchall()
    ]
    max_row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM usage_stats"
    ).fetchone()
    max_id = int(max_row[0]) if max_row else 0
    return _assemble_usage_fast(group_rows, timing_rows, flt, group_by, max_id)


def _assemble_usage_fast(
    group_rows: list[dict[str, Any]],
    timing_rows: list[dict[str, Any]],
    flt: dict[str, Any],
    group_by: list[str],
    max_id: int = 0,
) -> dict[str, Any]:
    start_day: date = flt["start"]
    end_day: date = flt["end"]
    by_day: dict[str, dict[str, Any]] = {}
    day_models: dict[str, dict[str, dict[str, Any]]] = {}
    day_specs: dict[str, dict[str, dict[str, Any]]] = {}
    by_model: dict[tuple[str, str], dict[str, Any]] = {}
    by_spec: dict[str, dict[str, Any]] = {}
    by_ws: dict[str, dict[str, Any]] = {}
    by_purpose: dict[str, dict[str, Any]] = {}
    totals = _new_stat_bucket()
    unlinked_cost = 0.0
    unlinked_tokens = 0
    unlinked_ws_keys: set[str] = set()

    want_model = "model" in group_by
    want_spec = "specialist" in group_by
    want_ws = "workspace" in group_by
    want_purpose = "purpose" in group_by

    def _touch_day(day: str) -> None:
        if day not in by_day:
            by_day[day] = _new_stat_bucket()
            day_models[day] = {}
            day_specs[day] = {}

    for r in group_rows:
        day = str(r["day"] or "")
        if not day:
            continue
        _touch_day(day)
        _accum_group_row(by_day[day], r)
        _accum_group_row(totals, r)
        model_id = str(r["model_id"] or "")
        spec = str(r["specialist"] or "")
        ws = str(r["workspace"] or "")
        purpose = str(r["purpose"] or "inference")
        has_thread = bool(r["has_thread"])
        toks = int(r["input_tokens"] or 0) + int(r["output_tokens"] or 0)
        cost = max(0.0, float(r["est_cost_usd"] or 0.0))
        if not has_thread:
            unlinked_cost += cost
            unlinked_tokens += toks
            unlinked_ws_keys.add(ws)
        if want_model:
            mkey = (model_id, str(r["provider_name"] or ""))
            _accum_group_row(by_model.setdefault(mkey, _new_stat_bucket()), r)
            dmb = day_models[day].setdefault(
                model_id, {"tokens": 0, "cost": 0.0}
            )
            dmb["tokens"] += toks
            dmb["cost"] += cost
        if want_spec:
            _accum_group_row(by_spec.setdefault(spec, _new_stat_bucket()), r)
            dsb = day_specs[day].setdefault(spec, {"tokens": 0, "cost": 0.0})
            dsb["tokens"] += toks
            dsb["cost"] += cost
        if want_ws:
            _accum_group_row(by_ws.setdefault(ws, _new_stat_bucket()), r)
        if want_purpose:
            _accum_group_row(
                by_purpose.setdefault(purpose, _new_stat_bucket()), r
            )

    for r in timing_rows:
        day = str(r["day"] or "")
        if day not in by_day:
            continue
        ttft = float(r["ttft_ms"] or 0.0)
        lat = float(r["latency_ms"] or 0.0)
        targets = [by_day[day], totals]
        if want_model:
            targets.append(
                by_model.setdefault(
                    (str(r["model_id"] or ""), str(r["provider_name"] or "")),
                    _new_stat_bucket(),
                )
            )
        if want_spec:
            targets.append(
                by_spec.setdefault(
                    str(r["specialist"] or ""), _new_stat_bucket()
                )
            )
        if want_ws:
            targets.append(
                by_ws.setdefault(str(r["workspace"] or ""), _new_stat_bucket())
            )
        if want_purpose:
            targets.append(
                by_purpose.setdefault(
                    str(r["purpose"] or "inference"), _new_stat_bucket()
                )
            )
        for b in targets:
            if ttft > 0:
                b["_ttfts"].append(ttft)
            if lat > 0:
                b["_latencies"].append(lat)

    series: list[dict[str, Any]] = []
    cur = start_day
    while cur <= end_day:
        key = cur.isoformat()
        entry: dict[str, Any] = {
            "day": key,
            **_finalize_bucket(by_day.get(key, _new_stat_bucket())),
        }
        if want_model:
            entry["by_model"] = {
                m: {
                    "tokens": v["tokens"],
                    "est_cost_usd": round(v["cost"], 6),
                }
                for m, v in sorted(day_models.get(key, {}).items())
            }
        if want_spec:
            entry["by_specialist"] = {
                s: {
                    "tokens": v["tokens"],
                    "est_cost_usd": round(v["cost"], 6),
                }
                for s, v in sorted(day_specs.get(key, {}).items())
            }
        series.append(entry)
        cur += timedelta(days=1)

    def _sorted_rank(
        mapping: dict[Any, dict[str, Any]], label_fn: Any
    ) -> list[dict[str, Any]]:
        out = [
            {**label_fn(k), **_finalize_bucket(b)} for k, b in mapping.items()
        ]
        out.sort(
            key=lambda x: (x["est_cost_usd"], x["total_tokens"]),
            reverse=True,
        )
        return out

    rankings: dict[str, Any] = {}
    if want_model:
        rankings["models"] = _sorted_rank(
            by_model,
            lambda k: {"model_id": k[0], "provider_name": k[1]},
        )
    if want_spec:
        rankings["specialists"] = _sorted_rank(
            by_spec, lambda k: {"specialist": k}
        )
    if want_ws:
        rankings["workspaces"] = _sorted_rank(
            by_ws,
            lambda k: {
                "workspace": k or "local",
                "unlinked": (not k) and ("" in unlinked_ws_keys),
            },
        )
    if want_purpose:
        rankings["purposes"] = _sorted_rank(
            by_purpose, lambda k: {"purpose": k}
        )
    fin_totals = _finalize_bucket(totals)
    fin_totals["unlinked_cost"] = round(unlinked_cost, 6)
    fin_totals["unlinked_tokens"] = unlinked_tokens
    return {
        "filters": flt["filters"],
        "group_by": group_by,
        "series": series,
        "rankings": rankings,
        "totals": fin_totals,
        "_max_id": max_id,
    }


def _parse_usage_filters(qp: Any, now_utc: datetime) -> dict[str, Any]:
    tz_offset = _parse_tz_offset(qp.get("tz_offset_min"))
    local_today = (now_utc + timedelta(minutes=tz_offset)).date()
    end_raw = str(qp.get("end") or "").strip()
    start_raw = str(qp.get("start") or "").strip()
    try:
        end_day = date.fromisoformat(end_raw) if end_raw else local_today
        start_day = (
            date.fromisoformat(start_raw)
            if start_raw
            else end_day - timedelta(days=13)
        )
    except ValueError as exc:
        raise ValueError(
            "invalid start/end date (expected YYYY-MM-DD)"
        ) from exc
    if start_day > end_day:
        raise ValueError("start must be <= end")
    if (end_day - start_day).days > 366:
        raise ValueError("date range exceeds 366 days")
    start_utc, end_utc = _local_bounds_utc(start_day, end_day, tz_offset)
    clauses = ["u.created_at >= ?", "u.created_at < ?"]
    params: list[Any] = [start_utc, end_utc]
    models = _csv_list(qp.get("models"))
    specialists = _csv_list(qp.get("specialists"))
    workspaces = [
        "" if w.strip().lower() in ("local", "__local__") else w
        for w in _csv_list(qp.get("workspaces"))
    ]
    purposes = _csv_list(qp.get("purposes"))
    for col, vals in (
        ("u.model_id", models),
        ("u.specialist", specialists),
        ("u.purpose", purposes),
    ):
        if vals:
            marks = ", ".join("?" for _ in vals)
            clauses.append(f"{col} IN ({marks})")
            params.extend(vals)
    if workspaces:
        non_empty = [w for w in workspaces if w]
        want_local = "" in workspaces
        ws_or: list[str] = []
        if non_empty:
            marks = ", ".join("?" for _ in non_empty)
            ws_or.append(f"COALESCE(th.workspace, '') IN ({marks})")
            params.extend(non_empty)
        if want_local:
            ws_or.append("(COALESCE(th.workspace, '') = '')")
        clauses.append("(" + " OR ".join(ws_or) + ")")
    status = str(qp.get("status") or "all").strip().lower()
    if status not in ("all", "success", "error", ""):
        raise ValueError("invalid status")
    if status in ("success", "error"):
        clauses.append("u.status = ?")
        params.append(status)
    return {
        "start": start_day,
        "end": end_day,
        "tz_offset_min": tz_offset,
        "where": " AND ".join(clauses),
        "params": params,
        "filters": {
            "start": start_day.isoformat(),
            "end": end_day.isoformat(),
            "tz_offset_min": tz_offset,
            "models": models,
            "specialists": specialists,
            "workspaces": workspaces,
            "purposes": purposes,
            "status": status or "all",
        },
    }


_USAGE_SELECT_SQL = (
    "SELECT u.id, u.created_at, u.day_utc, u.day_local, u.specialist, "
    "u.provider_name, u.model_id, u.input_tokens, u.output_tokens, "
    "u.cached_tokens, u.est_cost_usd, u.purpose, u.status, u.error_kind, "
    "u.ttft_ms, u.latency_ms, u.thread_key, u.task_id, u.session_id, "
    "u.watch_id, COALESCE(th.workspace, '') AS workspace "
    "FROM usage_stats u "
    "LEFT JOIN threads th ON th.thread_key = u.thread_key "
)


def _build_usage_tasks_payload(
    conn: sqlite3.Connection,
    flt: dict[str, Any],
    *,
    limit: int,
    sort: str,
) -> dict[str, Any]:
    base_where = flt["where"]
    params = list(flt["params"])
    meta_row = conn.execute(
        "SELECT "
        "COALESCE(SUM(CASE WHEN u.task_id = '' AND u.thread_key = '' "
        "THEN u.est_cost_usd ELSE 0 END), 0.0) AS u_cost, "
        "COALESCE(SUM(CASE WHEN u.task_id = '' AND u.thread_key = '' "
        "THEN u.input_tokens + u.output_tokens ELSE 0 END), 0) AS u_tok, "
        "COUNT(DISTINCT CASE WHEN u.task_id != '' OR u.thread_key != '' "
        "THEN CASE WHEN u.task_id != '' "
        "THEN 'task:' || u.task_id ELSE 'thread:' || u.thread_key END END) "
        "AS n_groups "
        "FROM usage_stats u "
        "LEFT JOIN threads th ON th.thread_key = u.thread_key "
        "WHERE " + base_where,
        params,
    ).fetchone()
    unlinked_cost = float(meta_row["u_cost"] or 0.0)
    unlinked_tokens = int(meta_row["u_tok"] or 0)
    total_groups = int(meta_row["n_groups"] or 0)
    grp_expr = (
        "CASE WHEN u.task_id != '' THEN 'task:' || u.task_id "
        "ELSE 'thread:' || u.thread_key END"
    )
    order_sql = (
        "SUM(MAX(0, u.input_tokens) + MAX(0, u.output_tokens)) DESC"
        if sort == "tokens"
        else "SUM(MAX(0.0, u.est_cost_usd)) DESC"
    )
    sql = (
        f"SELECT {grp_expr} AS grp_key, "
        "MAX(u.task_id) AS task_id, MAX(u.thread_key) AS thread_key, "
        "MAX(COALESCE(th.workspace, '')) AS workspace, "
        "MAX(COALESCE(th.custom_title, '')) AS thread_title, "
        "MAX(COALESCE(t.prompt, '')) AS task_prompt, "
        "MAX(COALESCE(t.status, '')) AS task_status, "
        "MAX(COALESCE(NULLIF(u.specialist, ''), t.specialist, '')) AS specialist, "
        "MAX(COALESCE(NULLIF(u.session_id, ''), t.session_id, '')) AS session_id, "
        "SUM(MAX(0, u.input_tokens)) AS input_tokens, "
        "SUM(MAX(0, u.output_tokens)) AS output_tokens, "
        "SUM(MAX(0, u.cached_tokens)) AS cached_tokens, "
        "SUM(MAX(0.0, u.est_cost_usd)) AS est_cost_usd, "
        "SUM(CASE WHEN u.status = 'error' THEN 0 ELSE 1 END) AS calls, "
        "SUM(CASE WHEN u.status = 'error' THEN 1 ELSE 0 END) AS error_calls, "
        "AVG(CASE WHEN u.ttft_ms > 0 THEN u.ttft_ms END) AS avg_ttft_ms, "
        "MAX(u.created_at) AS last_at "
        "FROM usage_stats u "
        "LEFT JOIN threads th ON th.thread_key = u.thread_key "
        "LEFT JOIN tasks t ON t.task_id = u.task_id "
        f"WHERE {base_where} AND (u.task_id != '' OR u.thread_key != '') "
        f"GROUP BY {grp_expr} "
        f"ORDER BY {order_sql}, MAX(u.created_at) DESC LIMIT ?"
    )
    rows = conn.execute(sql, (*params, limit)).fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        inp = int(r["input_tokens"] or 0)
        cached = int(r["cached_tokens"] or 0)
        prompt = str(r["task_prompt"] or "")
        thread_title = redact_secrets(str(r["thread_title"] or ""))
        title = _redacted_title(prompt, limit=80) or thread_title
        items.append(
            {
                "key": str(r["grp_key"]),
                "task_id": str(r["task_id"] or ""),
                "thread_key": str(r["thread_key"] or ""),
                "session_id": str(r["session_id"] or ""),
                "specialist": str(r["specialist"] or ""),
                "workspace": str(r["workspace"] or ""),
                "unlinked": not bool(r["workspace"]),
                "task_status": str(r["task_status"] or ""),
                "input_tokens": inp,
                "uncached_input_tokens": max(0, inp - cached),
                "output_tokens": int(r["output_tokens"] or 0),
                "cached_tokens": cached,
                "total_tokens": inp + int(r["output_tokens"] or 0),
                "calls": int(r["calls"] or 0),
                "error_calls": int(r["error_calls"] or 0),
                "last_at": str(r["last_at"] or ""),
                "title": title,
                "thread_title": thread_title,
                "est_cost_usd": round(float(r["est_cost_usd"] or 0.0), 6),
                "avg_ttft_ms": (
                    round(float(r["avg_ttft_ms"]), 1)
                    if r["avg_ttft_ms"] is not None
                    else 0.0
                ),
            }
        )
    return {
        "filters": flt["filters"],
        "sort": sort,
        "limit": limit,
        "items": items,
        "total_groups": total_groups,
        "unlinked_cost": round(unlinked_cost, 6),
        "unlinked_tokens": unlinked_tokens,
    }


def _build_usage_trace_payload(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    thread_key: str,
    limit: int,
) -> dict[str, Any]:
    if task_id:
        where = "u.task_id = ?"
        params: list[Any] = [task_id]
    else:
        where = "u.thread_key = ? AND u.thread_key != ''"
        params = [thread_key]
    rows = conn.execute(
        _USAGE_SELECT_SQL
        + "WHERE "
        + where
        + " ORDER BY u.created_at ASC, u.id ASC LIMIT ?",
        (*params, limit),
    ).fetchall()
    totals = _new_stat_bucket()
    items: list[dict[str, Any]] = []
    for r in rows:
        _accum_bucket(totals, r)
        items.append(
            {
                "id": int(r["id"]),
                "created_at": str(r["created_at"]),
                "day_utc": str(r["day_utc"]),
                "day_local": str(r["day_local"] or ""),
                "task_id": str(r["task_id"] or ""),
                "thread_key": str(r["thread_key"] or ""),
                "session_id": str(r["session_id"] or ""),
                "watch_id": str(r["watch_id"] or "") or None,
                "specialist": str(r["specialist"] or ""),
                "provider_name": str(r["provider_name"] or ""),
                "model_id": str(r["model_id"] or ""),
                "purpose": str(r["purpose"] or "inference"),
                "status": str(r["status"] or "success"),
                "error_kind": str(r["error_kind"] or ""),
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
                "cached_tokens": int(r["cached_tokens"] or 0),
                "est_cost_usd": round(float(r["est_cost_usd"] or 0.0), 6),
                "ttft_ms": round(float(r["ttft_ms"] or 0.0), 1),
                "latency_ms": round(float(r["latency_ms"] or 0.0), 1),
                "workspace": str(r["workspace"] or ""),
            }
        )
    return {
        "task_id": task_id,
        "thread_key": thread_key,
        "items": items,
        "totals": _finalize_bucket(totals),
    }


_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_L0_BUDGET_BYTES = 6 * 1024


def _safe_git_env(root: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(root),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }


async def _list_memory_commit_index(
    root: Path, limit: int = 60
) -> list[dict[str, Any]]:
    git_dir = root / ".git"
    if git_dir.is_symlink() or not git_dir.exists():
        return []
    res = await run_bounded_process(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.hooksPath=/dev/null",
            "log",
            "-n",
            str(limit),
            "--pretty=format:%H%x09%ct%x09%s",
        ],
        env=_safe_git_env(root),
        max_seconds=5.0,
        max_output_bytes=32 * 1024,
    )
    if res.returncode != 0:
        return []
    out: list[dict[str, Any]] = []
    for ln in res.stdout.splitlines():
        parts = ln.split("\t", 2)
        if len(parts) != 3 or not _GIT_SHA_RE.match(parts[0]):
            continue
        try:
            ts = int(parts[1])
        except ValueError:
            continue
        out.append({"sha": parts[0], "ts": ts, "subject": parts[2]})
    return out


def _match_run_commit(
    run: Mapping[str, Any], commits: list[dict[str, Any]]
) -> str:
    started = str(run.get("started_at") or "").replace("Z", "+00:00")
    try:
        st_ts = int(datetime.fromisoformat(started).timestamp())
    except ValueError:
        return ""
    expected = f"dream: digest {int(run.get('threads_scanned') or 0)}"
    best = ""
    best_delta = 9999
    for c in commits:
        delta = c["ts"] - st_ts
        if -5 <= delta <= 900 and abs(delta) < best_delta:
            if str(c["subject"]).startswith(expected):
                best = str(c["sha"])
                best_delta = abs(delta)
    return best


def _resolve_run_sha(
    run: Mapping[str, Any],
    commits: list[dict[str, Any]],
    *,
    allow_latest: bool = False,
    used_shas: set[str] | None = None,
) -> str:
    sha = _match_run_commit(run, commits)
    if not sha and allow_latest and str(run.get("status")) == "done":
        expected = f"dream: digest {int(run.get('threads_scanned') or 0)}"
        skip = used_shas or set()
        sha = next(
            (
                str(c["sha"])
                for c in commits
                if str(c["subject"]).startswith(expected)
                and str(c["sha"]) not in skip
            ),
            "",
        )
    return sha


def _dreaming_model_status(deps: HttpDaemonDeps) -> dict[str, Any]:
    # deps.model_router may be a provider getter (post-SIGHUP swaps).
    router = _resolve_model_router(deps)
    if router is None:
        return {
            "configured_alias": "",
            "active_alias": "",
            "model_id": "",
            "usable": False,
        }
    base = getattr(router, "_graph", None)
    base_default = str(getattr(base, "base_default", "") or "")
    cfg_fn = getattr(router, "configured_alias", None)
    alias = str(cfg_fn("dreaming") or "") if callable(cfg_fn) else base_default
    role_router = router.for_specialist("dreaming", alias or base_default)
    model_id = ""
    desc = getattr(role_router, "describe_models", None)
    if callable(desc):
        try:
            info = desc()
            active = info.get("active") or {}
            if isinstance(active, Mapping):
                model_id = str(
                    active.get("model_id") or active.get("alias") or ""
                )
        except Exception:  # noqa: BLE001
            model_id = ""
    usable_fn = getattr(role_router, "has_usable_backend", None)
    usable = bool(usable_fn()) if callable(usable_fn) else False
    return {
        "configured_alias": alias,
        "active_alias": alias or base_default,
        "model_id": model_id,
        "usable": usable,
    }


def _memory_inventory(root: Path | None) -> dict[str, Any]:
    if root is None or not root.is_dir():
        return {
            "l0_bytes": 0,
            "l0_budget_bytes": _L0_BUDGET_BYTES,
            "domain_count": 0,
            "atom_count": 0,
            "conflicts": [],
        }
    from nika.memory.memory_store import list_all_atoms

    l0_path = _resolve_contained_file(root, root / "MEMORY.md")
    l0_bytes = 0
    if l0_path is not None and l0_path.is_file():
        l0_bytes = len(l0_path.read_bytes())
    docs = list_all_atoms(root)
    atom_count = sum(
        1 for doc in docs.values() for a in doc.atoms if a.status == "active"
    )
    conflicts: list[str] = []
    c_path = _resolve_contained_file(root, root / "conflicts.log")
    if c_path is not None and c_path.is_file():
        raw = c_path.read_bytes()[-16 * 1024 :].decode(
            "utf-8", errors="replace"
        )
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        conflicts = [redact_secrets(ln)[:300] for ln in lines[-40:]]
    return {
        "l0_bytes": l0_bytes,
        "l0_budget_bytes": _L0_BUDGET_BYTES,
        "domain_count": len(docs),
        "atom_count": atom_count,
        "conflicts": conflicts,
    }


class DashboardApi:
    """Owner-authenticated read-only aggregates for the Studio Dashboard."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps

    async def get_dashboard(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._deps.ledger
        if ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        try:
            days = int(request.query_params.get("days", "14"))
        except ValueError:
            days = 14
        days = max(7, min(90, days))
        now = datetime.now(UTC)
        today = now.strftime("%Y-%m-%d")
        start_day = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        payload = await ledger._read_fast(
            lambda conn: _build_dashboard_payload(conn, days, today, start_day)
        )
        include_memory = request.query_params.get(
            "include_memory", "1"
        ) not in ("0", "false")
        if include_memory:
            payload["memory"] = await _load_memory_payload(self._deps)
        return JSONResponse(payload, headers={"Cache-Control": CACHE_NO_CACHE})

    async def get_memory(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        return JSONResponse(
            {"memory": await _load_memory_payload(self._deps)},
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    def _ledger_or_503(self) -> Any:
        return self._deps.ledger

    async def get_summary(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._ledger_or_503()
        if ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        try:
            tz_offset = _parse_tz_offset(
                request.query_params.get("tz_offset_min")
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        now_utc = datetime.now(UTC).replace(microsecond=0)
        now_utc = now_utc - timedelta(seconds=now_utc.second % 5)
        warn_usd = _resolve_daily_warn_usd(self._deps)
        payload = await ledger._read_fast(
            lambda conn: _build_summary_payload(
                conn,
                now_utc=now_utc,
                tz_offset_min=tz_offset,
                daily_warn_usd=warn_usd,
            )
        )
        fp = {
            "today": payload["today"],
            "exceeded": payload["budget"].get("exceeded"),
            "warn_usd": payload["budget"].get("daily_warn_usd"),
            "nd": [
                (x.get("task_id"), x.get("updated_at"))
                for x in payload["action_queue"]["need_decision"]
            ],
            "fail": [
                (x.get("task_id"), x.get("updated_at"))
                for x in payload["action_queue"]["recent_failures"]
            ],
            "act": [
                (x.get("task_id"), x.get("status"), x.get("updated_at"))
                for x in payload["action_queue"]["active"]
            ],
            "watch": [
                (w.get("watch_id"), w.get("state"), w.get("updated_at"))
                for w in payload["abnormal_watches"]
            ],
            "watches": [
                (
                    w.get("watch_id"),
                    w.get("state"),
                    w.get("wake_count"),
                    w.get("updated_at"),
                )
                for w in payload["watches"]
            ],
            "usage_daily": payload["usage_daily"],
        }
        raw = json.dumps(fp, sort_keys=True, ensure_ascii=False)
        etag = '"' + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32] + '"'
        headers = {"Cache-Control": CACHE_NO_CACHE, "ETag": etag}
        inm = request.headers.get("if-none-match", "")
        if inm and any(tag.strip() == etag for tag in inm.split(",")):
            return Response(status_code=304, headers=headers)
        return JSONResponse(payload, headers=headers)

    async def get_usage(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._ledger_or_503()
        if ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        qp = request.query_params
        group_by = _csv_list(qp.get("group_by")) or [
            "day",
            "model",
            "specialist",
            "workspace",
        ]
        allowed = {"day", "model", "specialist", "workspace", "purpose"}
        bad = [g for g in group_by if g not in allowed]
        if bad:
            return JSONResponse(
                {"error": f"invalid group_by: {bad[0]}"}, status_code=400
            )
        try:
            flt = _parse_usage_filters(qp, datetime.now(UTC))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ledger_id = (
            ledger.get_db_epoch()
            if hasattr(ledger, "get_db_epoch")
            else str(getattr(ledger, "path", ""))
        )
        cache_key = (
            f"{ledger_id}:{flt['start'].isoformat()}:{flt['end'].isoformat()}:"
            f"{request.url.query}"
        )
        now_mono = time.monotonic()
        with _USAGE_CACHE_LOCK:
            hit = _USAGE_CACHE.get(cache_key)
        if hit is not None and now_mono - hit[0] < _USAGE_CACHE_TTL_SEC:
            cur_fp = await ledger.usage_cache_fingerprint()
            if cur_fp == hit[1]:
                return JSONResponse(
                    hit[2], headers={"Cache-Control": CACHE_NO_CACHE}
                )

        def _query_snapshot(
            conn: sqlite3.Connection,
        ) -> tuple[Any, dict[str, Any]]:
            # Read the fingerprint and usage aggregates inside one WAL snapshot
            # so concurrent writes can never pair stale data with a fresh fp.
            if not conn.in_transaction:
                conn.execute("BEGIN")
            try:
                fp = ledger.usage_cache_fingerprint_locked(conn)
                built = _query_usage_fast(conn, flt, group_by)
            finally:
                if conn.in_transaction:
                    conn.execute("COMMIT")
            return fp, built

        fp, built = await _read_usage_offloop(ledger, _query_snapshot)
        with _USAGE_CACHE_LOCK:
            if len(_USAGE_CACHE) > 64:
                _USAGE_CACHE.clear()
            _USAGE_CACHE[cache_key] = (now_mono, fp, built)
        return JSONResponse(built, headers={"Cache-Control": CACHE_NO_CACHE})

    async def get_usage_tasks(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._ledger_or_503()
        if ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        qp = request.query_params
        try:
            flt = _parse_usage_filters(qp, datetime.now(UTC))
            limit = int(qp.get("limit", "50"))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        limit = min(200, max(1, limit))
        sort = str(qp.get("sort") or "cost").strip().lower()
        if sort not in ("cost", "tokens"):
            return JSONResponse({"error": "invalid sort"}, status_code=400)
        payload = await _read_usage_offloop(
            ledger,
            lambda conn: _build_usage_tasks_payload(
                conn, flt, limit=limit, sort=sort
            ),
        )
        return JSONResponse(payload, headers={"Cache-Control": CACHE_NO_CACHE})

    async def get_usage_trace(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._ledger_or_503()
        if ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        qp = request.query_params
        task_id = str(qp.get("task_id") or "").strip()[:200]
        thread_key = str(qp.get("thread_key") or "").strip()[:256]
        if not task_id and not thread_key:
            return JSONResponse(
                {"error": "task_id_or_thread_key_required"}, status_code=400
            )
        try:
            limit = int(qp.get("limit", "200"))
        except ValueError:
            return JSONResponse({"error": "invalid limit"}, status_code=400)
        limit = min(500, max(1, limit))
        payload = await _read_usage_offloop(
            ledger,
            lambda conn: _build_usage_trace_payload(
                conn,
                task_id=task_id,
                thread_key=thread_key,
                limit=limit,
            ),
        )
        return JSONResponse(payload, headers={"Cache-Control": CACHE_NO_CACHE})

    async def get_dreaming(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._ledger_or_503()
        if ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        try:
            limit = int(request.query_params.get("limit", "20"))
        except ValueError:
            return JSONResponse({"error": "invalid_limit"}, status_code=400)
        limit = min(100, max(1, limit))
        root = _resolve_memory_root(self._deps)
        runs = await ledger.list_dreaming_runs(limit=limit)
        inv = await asyncio.to_thread(_memory_inventory, root)
        conflicts = inv.pop("conflicts")
        commits = (
            await _list_memory_commit_index(root) if root is not None else []
        )
        latest_sha = ""
        for c in commits:
            if str(c["subject"]).startswith("dream: digest"):
                latest_sha = str(c["sha"])
                break
        used_shas: set[str] = set()
        for idx, run in enumerate(runs):
            sha = _resolve_run_sha(
                run, commits, allow_latest=idx == 0, used_shas=used_shas
            )
            if sha:
                used_shas.add(sha)
            run["memory_commit_sha"] = sha
        last_run = (
            str(runs[0].get("started_at") or "")
            if runs
            else str(await ledger.latest_dreamed_at() or "")
        )
        model_info = _dreaming_model_status(self._deps)
        status = {
            "enabled": root is not None,
            **model_info,
            "hot_reload": True,
            "last_run_at": last_run,
            **inv,
        }
        return JSONResponse(
            {
                "status": status,
                "runs": runs,
                "conflicts": conflicts,
                "memory_commit_sha": latest_sha,
            },
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    async def get_dreaming_diff(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._ledger_or_503()
        if ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        root = _resolve_memory_root(self._deps)
        if root is None or not (root / ".git").exists():
            return JSONResponse(
                {
                    "run_id": "",
                    "commit_sha": "",
                    "patch": "",
                    "truncated": False,
                }
            )
        qp = request.query_params
        sha = str(qp.get("commit") or "").strip()
        run_id = str(qp.get("run_id") or "").strip()[:80]
        if not sha and run_id:
            runs = await ledger.list_dreaming_runs(limit=200)
            idx = next(
                (
                    i
                    for i, r in enumerate(runs)
                    if str(r.get("run_id")) == run_id
                ),
                None,
            )
            if idx is not None:
                commits = await _list_memory_commit_index(root)
                used = {str(r.get("memory_commit_sha")) for r in runs[:idx]}
                sha = _resolve_run_sha(
                    runs[idx],
                    commits,
                    allow_latest=idx == 0,
                    used_shas=used,
                )
        if not sha:
            return JSONResponse(
                {
                    "run_id": run_id,
                    "commit_sha": "",
                    "patch": "",
                    "truncated": False,
                }
            )
        if not _GIT_SHA_RE.match(sha):
            return JSONResponse({"error": "invalid_commit"}, status_code=400)
        res = await run_bounded_process(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "core.hooksPath=/dev/null",
                "show",
                "--format=",
                "--unified=2",
                sha,
                "--",
                "domains",
                "MEMORY.md",
                "proposals/skills.json",
            ],
            env=_safe_git_env(root),
            max_seconds=5.0,
            max_output_bytes=64 * 1024,
        )
        if res.returncode != 0:
            return JSONResponse({"error": "git_show_failed"}, status_code=404)
        patch = redact_secrets(res.stdout)
        truncated = len(patch) > 32 * 1024
        if truncated:
            patch = patch[: 32 * 1024]
        return JSONResponse(
            {
                "run_id": run_id,
                "commit_sha": sha,
                "patch": patch,
                "truncated": truncated,
            },
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    async def put_budget(self, request: Request) -> Response:
        """Update the shared daily budget alert line and persist it."""
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        raw_body, within_limit = await _read_bounded_body(
            request, _BUDGET_JSON_MAX_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"ok": False, "error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse(
                {"ok": False, "error": ERR_INVALID_JSON}, status_code=400
            )
        try:
            value = _parse_daily_warn_usd(payload.get("daily_warn_usd"))
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        router = _live_model_router(self._deps)
        config_path = _budget_config_path(self._deps)
        if router is None or config_path is None:
            return JSONResponse(
                {"ok": False, "error": "budget_config_unavailable"},
                status_code=503,
            )
        try:
            await asyncio.to_thread(write_daily_warn_usd, config_path, value)
        except OSError as exc:
            return JSONResponse(
                {"ok": False, "error": f"budget_config_write_failed: {exc}"},
                status_code=503,
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": f"budget_config_invalid: {exc}"},
                status_code=500,
            )
        router._daily_warn_usd = value
        return JSONResponse(
            {"ok": True, "daily_warn_usd": value},
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    def routes(self) -> list[Route]:
        return [
            Route("/api/dashboard", self.get_dashboard, methods=["GET"]),
            Route("/api/dashboard/memory", self.get_memory, methods=["GET"]),
            Route("/api/dashboard/summary", self.get_summary, methods=["GET"]),
            Route("/api/dashboard/budget", self.put_budget, methods=["PUT"]),
            Route("/api/dashboard/usage", self.get_usage, methods=["GET"]),
            Route(
                "/api/dashboard/usage/tasks",
                self.get_usage_tasks,
                methods=["GET"],
            ),
            Route(
                "/api/dashboard/usage/trace",
                self.get_usage_trace,
                methods=["GET"],
            ),
            Route(
                "/api/dashboard/dreaming",
                self.get_dreaming,
                methods=["GET"],
            ),
            Route(
                "/api/dashboard/dreaming/diff",
                self.get_dreaming_diff,
                methods=["GET"],
            ),
        ]
