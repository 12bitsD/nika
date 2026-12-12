"""Read-only Studio Dashboard API: bounded/indexed aggregates + shared memory."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .http_auth import _require_web_auth
from .http_errors import CACHE_NO_CACHE
from .ledger_records import truncate_thread_title
from .memory_prefix import _resolve_contained_file
from .proc import run_bounded_process
from .redaction import _SECRET_PATTERNS as _SECRET_PATTERNS
from .redaction import redact_secrets as redact_secrets

if TYPE_CHECKING:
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


def _read_skill_proposals(root: Path) -> list[dict[str, str]]:
    import json

    path = _resolve_contained_file(root, root / "proposals" / "skills.json")
    if path is None:
        return []
    raw = _read_capped(path)
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    out: list[dict[str, str]] = []
    for item in items[:100]:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "title": str(item.get("title", ""))[:120],
                "trigger": str(item.get("trigger", ""))[:240],
                "do_instead": str(item.get("do_instead", ""))[:400],
                "evidence": str(item.get("evidence", ""))[:240],
                "target": str(item.get("target", ""))[:120],
            }
        )
    return out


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
                "updated_at": datetime.fromtimestamp(
                    mtime, tz=UTC
                ).isoformat(),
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


def _build_dashboard_payload(
    conn: sqlite3.Connection, days: int, today: str, start_day: str
) -> dict[str, Any]:
    day_rows = conn.execute(SQL_USAGE_DAILY, (start_day,)).fetchall()
    by_day = {str(r["day_utc"]): r for r in day_rows}
    usage_daily: list[dict[str, Any]] = []
    period_tokens = 0
    period_cost = 0.0
    for offset in range(days - 1, -1, -1):
        day = (
            datetime.fromisoformat(today).replace(tzinfo=UTC)
            - timedelta(days=offset)
        ).strftime("%Y-%m-%d")
        r = by_day.get(day)
        inp = int(r["input_tokens"]) if r is not None else 0
        outp = int(r["output_tokens"]) if r is not None else 0
        cached = int(r["cached_tokens"]) if r is not None else 0
        cost = round(float(r["est_cost_usd"]), 6) if r is not None else 0.0
        period_tokens += inp + outp
        period_cost += cost
        usage_daily.append(
            {
                "day": day,
                "input_tokens": inp,
                "output_tokens": outp,
                "cached_tokens": cached,
                "est_cost_usd": cost,
            }
        )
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
    task_spec_rows = conn.execute(SQL_TASK_COUNTS_BY_SPECIALIST).fetchall()
    if extra_names:
        marks = ", ".join("?" for _ in extra_names)
        task_spec_rows = list(task_spec_rows) + list(
            conn.execute(
                "SELECT specialist, status, COUNT(*) AS n FROM tasks "
                f"WHERE specialist IN ({marks}) AND kind != 'consult' "
                "GROUP BY specialist, status",
                extra_names,
            ).fetchall()
        )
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
        ),
        reverse=True,
    )
    day_keys = [d["day"] for d in usage_daily]
    specialists_out: list[dict[str, Any]] = []
    for name in (*DASHBOARD_SPECIALISTS, *extra_names):
        spec = specs[name]
        rows = conn.execute(SQL_RECENT_TASKS, (name,)).fetchall()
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
                "daily_tokens": [
                    spec["daily"].get(day, 0) for day in day_keys
                ],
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
        return JSONResponse(
            payload, headers={"Cache-Control": CACHE_NO_CACHE}
        )

    async def get_memory(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        return JSONResponse(
            {"memory": await _load_memory_payload(self._deps)},
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    def routes(self) -> list[Route]:
        return [
            Route("/api/dashboard", self.get_dashboard, methods=["GET"]),
            Route(
                "/api/dashboard/memory", self.get_memory, methods=["GET"]
            ),
        ]
