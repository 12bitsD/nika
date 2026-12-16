"""Read-only task and thread phase-timeline HTTP endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from nextloop import project_traces
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.contracts import TASK_TERMINAL_STATUSES, OutputEvent
from nika.error_view import redact_display_text
from nika.runtime.timeline import (
    build_task_timeline_with_parts,
    build_thread_timeline,
    find_turn_ranges_by_input_id,
    now_iso,
    parse_ts_ms,
)
from nika.storage.ledger_records import TaskRecord, _row_to_output, _row_to_task

from .http_auth import _require_web_auth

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

    @staticmethod
    def _project_one(
        task: TaskRecord,
        raw_events: tuple[Any, ...],
        events: tuple[OutputEvent, ...],
        children: list[TaskRecord],
        hi_ms: float,
    ) -> tuple[dict[str, Any], dict[str, list[tuple[float, float]]]]:
        traces = project_traces(raw_events) if raw_events else ()
        payload, parts = build_task_timeline_with_parts(
            task,
            traces=traces,
            output_events=events,
            children=children,
            now_ms=hi_ms,
            raw_events=raw_events,
        )
        return _redact_timeline(payload), parts

    def _project_batch(
        self,
        tasks: list[TaskRecord],
        raw_by_id: Sequence[tuple[Any, ...]],
        events_by_id: dict[str, tuple[OutputEvent, ...]],
        children_by_id: dict[str, list[TaskRecord]],
    ) -> list[tuple[dict[str, Any], dict[str, list[tuple[float, float]]]]]:
        return [
            self._project_one(
                task,
                raw_by_id[idx],
                events_by_id.get(task.task_id, ()),
                children_by_id.get(task.task_id, []),
                self._task_hi_ms(task),
            )
            for idx, task in enumerate(tasks)
        ]

    async def _build_one(
        self,
        task: TaskRecord,
        events: tuple[OutputEvent, ...],
        children: list[TaskRecord],
        turn_range: tuple[int, int] | None,
        hi_ms: float,
    ) -> tuple[dict[str, Any], dict[str, list[tuple[float, float]]]]:
        raw_events: tuple[Any, ...] = ()
        store = _resolve_store(self._deps)
        if store is not None and turn_range is not None and task.session_id:
            raw_events = tuple(
                await store.load_turn_range(
                    task.session_id, turn_range[0], turn_range[1]
                )
            )
        return await asyncio.to_thread(
            self._project_one, task, raw_events, events, children, hi_ms
        )

    @staticmethod
    def _task_hi_ms(task: TaskRecord) -> float:
        terminal = task.status in TASK_TERMINAL_STATUSES
        hi_ms = parse_ts_ms(task.updated_at if terminal else "")
        if not terminal or hi_ms <= 0:
            hi_ms = parse_ts_ms(now_iso())
        return hi_ms

    @staticmethod
    def _read_output_events_for_tasks(
        conn: Any, tk: str, task_ids: Sequence[str]
    ) -> dict[str, tuple[OutputEvent, ...]]:
        """Batched head+tail output events for up to 20 tasks in two queries."""
        if not task_ids:
            return {}
        ph = ",".join("?" for _ in task_ids)
        by_seq: dict[str, dict[int, Any]] = {tid: {} for tid in task_ids}
        cur = conn.execute(
            f"SELECT * FROM output_events WHERE thread_key = ? AND task_id IN ({ph}) "
            "ORDER BY seq DESC",
            (tk, *task_ids),
        )
        remaining = set(task_ids)
        try:
            while remaining:
                batch = cur.fetchmany(4096)
                if not batch:
                    break
                for r in batch:
                    tid = str(r["task_id"])
                    if tid not in remaining:
                        continue
                    bucket = by_seq[tid]
                    bucket[int(r["seq"])] = r
                    if len(bucket) >= 4000:
                        remaining.discard(tid)
        finally:
            cur.close()
        head_cur = conn.execute(
            f"SELECT * FROM output_events WHERE thread_key = ? AND task_id IN ({ph}) "
            "AND kind IN ('task_started', 'need_decision', 'text_delta') "
            "ORDER BY seq ASC",
            (tk, *task_ids),
        )
        head_counts = {tid: 0 for tid in task_ids}
        head_remaining = set(task_ids)
        try:
            while head_remaining:
                batch = head_cur.fetchmany(1024)
                if not batch:
                    break
                for r in batch:
                    tid = str(r["task_id"])
                    if tid not in head_remaining:
                        continue
                    by_seq[tid][int(r["seq"])] = r
                    head_counts[tid] += 1
                    if head_counts[tid] >= 64:
                        head_remaining.discard(tid)
        finally:
            head_cur.close()
        return {
            tid: tuple(_row_to_output(rows[s]) for s in sorted(rows))
            for tid, rows in by_seq.items()
        }

    @staticmethod
    def _read_children_for_tasks(
        conn: Any, task_ids: Sequence[str]
    ) -> dict[str, list[TaskRecord]]:
        if not task_ids:
            return {}
        ph = ",".join("?" for _ in task_ids)
        rows = conn.execute(
            f"SELECT * FROM tasks WHERE parent_task_id IN ({ph}) "
            "ORDER BY created_at ASC",
            tuple(task_ids),
        ).fetchall()
        grouped: dict[str, list[TaskRecord]] = {tid: [] for tid in task_ids}
        for r in rows:
            pid = str(r["parent_task_id"] or "")
            bucket = grouped.get(pid)
            if bucket is not None and len(bucket) < 128:
                bucket.append(_row_to_task(r))
        return grouped

    async def _load_one(
        self,
        task: TaskRecord,
        turns_by_id: dict[str, tuple[int, int] | None] | None = None,
    ) -> tuple[dict[str, Any], dict[str, list[tuple[float, float]]]]:
        ledger = self._deps.ledger
        assert ledger is not None

        def _snap(
            conn: Any, _seq: int
        ) -> tuple[
            tuple[OutputEvent, ...], list[TaskRecord], tuple[int, int] | None
        ]:
            events = self._read_output_events_for_tasks(
                conn, task.thread_key, (task.task_id,)
            ).get(task.task_id, ())
            children = self._read_children_for_tasks(conn, (task.task_id,)).get(
                task.task_id, []
            )
            turns = (
                turns_by_id.get(task.task_id)
                if turns_by_id is not None
                else find_turn_ranges_by_input_id(conn, [task]).get(
                    task.task_id
                )
            )
            return events, children, turns

        _, (events, children, turn_range) = await ledger.read_snapshot_locked(
            _snap
        )
        return await self._build_one(
            task, events, children, turn_range, self._task_hi_ms(task)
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
        payload, _parts = await self._load_one(task)
        return JSONResponse(payload)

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

        def _snap_thread(
            conn: Any, _seq: int
        ) -> tuple[
            list[TaskRecord],
            dict[str, tuple[int, int] | None],
            dict[str, tuple[OutputEvent, ...]],
            dict[str, list[TaskRecord]],
        ]:
            tasks = [
                _row_to_task(r)
                for r in conn.execute(
                    "SELECT * FROM (SELECT rowid AS _rid, * FROM tasks "
                    f"WHERE thread_key = ? AND kind IN ({ph}) "
                    "ORDER BY created_at DESC, _rid DESC LIMIT ?) "
                    "ORDER BY created_at ASC, _rid ASC",
                    (tk, *_VISIBLE_KINDS, limit),
                ).fetchall()
            ]
            ids = [t.task_id for t in tasks]
            turns_by_id = find_turn_ranges_by_input_id(conn, tasks)
            events_by_id = self._read_output_events_for_tasks(conn, tk, ids)
            children_by_id = self._read_children_for_tasks(conn, ids)
            return tasks, turns_by_id, events_by_id, children_by_id

        (
            _,
            (tasks, turns_by_id, events_by_id, children_by_id),
        ) = await self._deps.ledger.read_snapshot_locked(_snap_thread)
        store = _resolve_store(self._deps)

        async def _load_raw(t: TaskRecord) -> tuple[Any, ...]:
            tr = turns_by_id.get(t.task_id)
            if store is None or tr is None or not t.session_id:
                return ()
            return tuple(
                await store.load_turn_range(t.session_id, tr[0], tr[1])
            )

        raw_by_id = await asyncio.gather(*(_load_raw(t) for t in tasks))
        built = await asyncio.to_thread(
            self._project_batch, tasks, raw_by_id, events_by_id, children_by_id
        )
        timelines = [p for p, _ in built]
        body = build_thread_timeline(
            timelines, task_parts=[pt for _, pt in built]
        )
        body["thread_key"] = tk
        return JSONResponse(body)
