"""Read-only task and thread phase-timeline HTTP endpoints."""

from __future__ import annotations

from typing import Any

from nextloop import project_traces
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .contracts import TASK_TERMINAL_STATUSES, OutputEvent
from .error_view import redact_display_text
from .http_auth import _require_web_auth
from .ledger_records import TaskRecord, _row_to_output, _row_to_task
from .timeline import (
    build_task_timeline,
    build_thread_timeline,
    find_turn_range_for_task,
    parse_ts_ms,
)

_VISIBLE_KINDS = ("ingress", "dispatch", "consult")


def _resolve_store(deps: Any) -> Any | None:
    sched = deps.scheduler or getattr(deps.feishu_adapter, "_scheduler", None)
    if sched is not None and getattr(sched, "_deps", None) is not None:
        return sched._deps.store
    return None


def _redact_timeline(payload: dict[str, Any]) -> dict[str, Any]:
    for attempt in payload.get("attempts", []):
        if attempt.get("error"):
            attempt["error"] = redact_display_text(str(attempt["error"]))
    for retry in payload.get("retries", []):
        if retry.get("error"):
            retry["error"] = redact_display_text(str(retry["error"]))
    return payload


class TimelineApi:
    """Serves task/card phase timelines without any hot-path writes."""

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def routes(self) -> list[Route]:
        return [
            Route(
                "/api/threads/{thread_key:path}/tasks/{task_id}/timeline",
                self.get_task_timeline,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/timeline",
                self.get_thread_timeline,
                methods=["GET"],
            ),
        ]

    def _guard(self, request: Request) -> Response | None:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return deny
        if self._deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        return None

    async def _load_one(self, task: TaskRecord) -> dict[str, Any]:
        ledger = self._deps.ledger
        assert ledger is not None
        terminal = task.status in TASK_TERMINAL_STATUSES
        hi_ms = parse_ts_ms(task.updated_at if terminal else "")
        if not terminal or hi_ms <= 0:
            from .timeline import now_iso

            hi_ms = parse_ts_ms(now_iso())
        lo_ms = parse_ts_ms(task.created_at)

        def _snap(
            conn: Any, _seq: int
        ) -> tuple[
            tuple[OutputEvent, ...], list[TaskRecord], tuple[int, int] | None
        ]:
            oe_rows = conn.execute(
                "SELECT * FROM output_events WHERE task_id = ? "
                "ORDER BY seq DESC LIMIT 4000",
                (task.task_id,),
            ).fetchall()
            events = tuple(_row_to_output(r) for r in reversed(oe_rows))
            children = [
                _row_to_task(r)
                for r in conn.execute(
                    "SELECT * FROM tasks WHERE parent_task_id = ? "
                    "ORDER BY created_at ASC LIMIT 128",
                    (task.task_id,),
                ).fetchall()
            ]
            turns = find_turn_range_for_task(
                conn, task.session_id, lo_ms, hi_ms
            )
            return events, children, turns

        _, (events, children, turn_range) = await ledger.read_snapshot_locked(
            _snap
        )
        traces: tuple[Any, ...] = ()
        store = _resolve_store(self._deps)
        if store is not None and turn_range is not None and task.session_id:
            raw_events = await store.load_turn_range(
                task.session_id, turn_range[0], turn_range[1]
            )
            traces = project_traces(raw_events)
        return _redact_timeline(
            build_task_timeline(
                task,
                traces=traces,
                output_events=events,
                children=children,
                now_ms=hi_ms,
            )
        )

    async def get_task_timeline(self, request: Request) -> Response:
        deny = self._guard(request)
        if deny is not None:
            return deny
        assert self._deps.ledger is not None
        tk = str(request.path_params["thread_key"])
        task_id = str(request.path_params["task_id"])
        task = await self._deps.ledger.get_task(task_id)
        if task is None or task.thread_key != tk:
            return JSONResponse({"error": "task_not_found"}, status_code=404)
        return JSONResponse(await self._load_one(task))

    async def get_thread_timeline(self, request: Request) -> Response:
        deny = self._guard(request)
        if deny is not None:
            return deny
        assert self._deps.ledger is not None
        tk = str(request.path_params["thread_key"])
        raw_limit = request.query_params.get("limit", "8")
        limit = max(1, min(20, int(raw_limit) if raw_limit.isdigit() else 8))
        thread = await self._deps.ledger.get_thread(tk)
        if thread is None:
            return JSONResponse({"error": "thread_not_found"}, status_code=404)
        ph = ",".join("?" for _ in _VISIBLE_KINDS)
        _, tasks = await self._deps.ledger.read_snapshot_locked(
            lambda conn, _s: [
                _row_to_task(r)
                for r in conn.execute(
                    "SELECT * FROM (SELECT rowid AS _rid, * FROM tasks "
                    f"WHERE thread_key = ? AND kind IN ({ph}) "
                    "ORDER BY created_at DESC, _rid DESC LIMIT ?) "
                    "ORDER BY created_at ASC, _rid ASC",
                    (tk, *_VISIBLE_KINDS, limit),
                ).fetchall()
            ]
        )
        timelines = [await self._load_one(t) for t in tasks]
        body = build_thread_timeline(timelines)
        body["thread_key"] = tk
        return JSONResponse(body)
