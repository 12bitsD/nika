"""Read-only Studio Dashboard API: bounded/indexed aggregates + shared memory."""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .http_auth import _require_web_auth
from .http_errors import CACHE_NO_CACHE
from .memory_prefix import _resolve_contained_file
from .proc import run_bounded_process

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
    f"WHERE specialist IN ({SPEC_IN}) GROUP BY specialist, status"
)
SQL_TASK_STATUS_OVERVIEW = (
    "SELECT status, COUNT(*) AS n FROM tasks "
    f"WHERE status IN ({_ALL_TASK_STATUSES}) GROUP BY status"
)
SQL_WATCH_COUNTS = "SELECT state, COUNT(*) AS n FROM watches GROUP BY state"
SQL_RECENT_TASKS = (
    "SELECT task_id, thread_key, substr(prompt, 1, 80) AS title, status, "
    "specialist, created_at, watch_id FROM tasks "
    "WHERE specialist = ? AND kind != 'consult' "
    "ORDER BY created_at DESC, rowid DESC LIMIT 6"
)

_MEMORY_FILE_CAP = 32 * 1024
_TOPICS_CAP = 30
_SECRET_PATTERNS = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
        r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
    ),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"gh[pousr]?_[A-Za-z0-9_]{16,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{12,}"),
    re.compile(
        r"(?i)(secret|api_key|password|token)\s*[:=]\s*"
        r"[\"']?[A-Za-z0-9+/=_-]{16,}"
    ),
)
_ACTIVE_WATCH_STATES = frozenset(
    {"active", "sleeping", "waiting_event", "planning"}
)


def redact_secrets(text: str) -> str:
    """Strip common API tokens, Bearer headers, and private key headers."""
    out = text
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("[REDACTED]", out)
    return out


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


def _read_memory_files(root: Path) -> dict[str, Any]:
    if root.is_symlink() or not root.is_dir():
        return {"global_memory": "", "activity_log": "", "topics": []}
    global_md = _read_capped(_resolve_contained_file(root, root / "MEMORY.md"))
    log_md = _read_capped(_resolve_contained_file(root, root / "log.md"))
    topics_dir = root / "topics"
    entries: list[tuple[float, str, Path]] = []
    if not topics_dir.is_symlink() and topics_dir.is_dir():
        try:
            candidates = sorted(topics_dir.iterdir())
        except OSError:
            candidates = []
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
            mtime = st.st_mtime
            entries.append((mtime, cand.stem, resolved))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    topics: list[dict[str, Any]] = []
    for mtime, slug, resolved in entries[:_TOPICS_CAP]:
        content = _read_capped(resolved)
        updated = datetime.fromtimestamp(mtime, tz=UTC).isoformat()
        topics.append(
            {
                "slug": slug,
                "title": _topic_title(slug, content),
                "content": content,
                "updated_at": updated,
            }
        )
    return {
        "global_memory": global_md,
        "activity_log": log_md,
        "topics": topics,
    }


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
    for r in conn.execute(SQL_USAGE_BY_SPECIALIST, (start_day,)).fetchall():
        spec = specs.get(str(r["specialist"]))
        if spec is None:
            continue
        spec["input_tokens"] += int(r["input_tokens"])
        spec["output_tokens"] += int(r["output_tokens"])
        spec["est_cost_usd"] += float(r["est_cost_usd"])
        spec["daily"][str(r["day_utc"])] = int(r["tokens"])
    for r in conn.execute(SQL_TASK_COUNTS_BY_SPECIALIST).fetchall():
        spec = specs.get(str(r["specialist"]))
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
    day_keys = [d["day"] for d in usage_daily]
    specialists_out: list[dict[str, Any]] = []
    for name in DASHBOARD_SPECIALISTS:
        spec = specs[name]
        rows = conn.execute(SQL_RECENT_TASKS, (name,)).fetchall()
        recent = [
            {
                "task_id": str(t["task_id"]),
                "thread_key": str(t["thread_key"]),
                "title": str(t["title"] or "").strip(),
                "status": str(t["status"]),
                "specialist": name,
                "created_at": str(t["created_at"]),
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
    return {
        "days": days,
        "overview": overview,
        "usage_daily": usage_daily,
        "specialists": specialists_out,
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
        root = _resolve_memory_root(self._deps)
        memory_files = (
            await asyncio.to_thread(_read_memory_files, root)
            if root is not None
            else {"global_memory": "", "activity_log": "", "topics": []}
        )
        commits = (
            await _read_memory_commits(root) if root is not None else []
        )
        payload["memory"] = {**memory_files, "commits": commits}
        return JSONResponse(
            payload, headers={"Cache-Control": CACHE_NO_CACHE}
        )

    def routes(self) -> list[Route]:
        return [Route("/api/dashboard", self.get_dashboard, methods=["GET"])]
