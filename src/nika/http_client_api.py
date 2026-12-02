"""Authenticated thread listing, history, message, control, and SSE APIs."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SpeakerContext,
    StateSyncState,
    TaskKind,
    TaskStatus,
)
from .http_auth import _require_web_auth
from .http_errors import (
    CACHE_NO_CACHE,
    ERR_ATTACHMENTS_UNAVAILABLE,
    ERR_INVALID_JSON,
    ERR_SCHEDULER_UNAVAILABLE,
)
from .http_io import _parse_ascii_uint, _parse_json_object, _str_field
from .http_sse import (
    _event_wire_dict,
    _parse_after_seq,
    _read_history_events,
    _sse_event_stream,
)
from .ledger_records import TaskRecord, ThreadRecord

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps


def _turn_wire_dict(task: TaskRecord) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "prompt": task.prompt,
        "specialist": str(task.specialist),
        "created_at": task.created_at,
        "status": task.status.value,
    }


def _thread_wire_dict(row: ThreadRecord, title: str) -> dict[str, Any]:
    return {
        "thread_key": row.thread_key,
        "title": title,
        "source": row.source,
        "workspace": row.workspace,
        "active_task_id": row.active_task_id,
        "last_specialist": row.last_specialist,
        "archived_at": row.archived_at,
        "updated_at": row.updated_at,
    }


def _resolve_message_attachments(
    deps: HttpDaemonDeps, text: str, raw_ids: Any
) -> tuple[tuple[Any, ...], Response | None]:
    if raw_ids is None:
        ids: list[Any] = []
    elif isinstance(raw_ids, list):
        ids = raw_ids
    else:
        return (), JSONResponse(
            {"error": "invalid_attachment_ids"}, status_code=400
        )
    store = deps.attachments
    if ids and store is None:
        return (), JSONResponse(
            {"error": ERR_ATTACHMENTS_UNAVAILABLE}, status_code=503
        )
    refs = []
    for aid in ids:
        assert store is not None
        ref = store.get_ref(str(aid))
        if ref is None:
            return (), JSONResponse(
                {"error": "attachment_not_found"}, status_code=404
            )
        refs.append(ref)
    resolved = tuple(refs)
    if not text and not resolved:
        return (), JSONResponse({"error": "empty_message"}, status_code=400)
    return resolved, None


def _web_envelope(
    *,
    tk: str,
    text: str,
    refs: tuple[Any, ...],
    payload: Mapping[str, Any],
) -> IngressEnvelope:
    return IngressEnvelope(
        event_id=f"web:{tk}:{time.time_ns()}",
        source=IngressSource.WEB,
        thread_key=tk,
        prompt=text or "[附件]",
        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        actor_id="web_owner",
        speaker=SpeakerContext(actor_id="web_owner", is_owner=True),
        attachments=refs,
        requested_specialist=_str_field(payload, "specialist") or None,
        requested_workspace=_str_field(payload, "workspace") or None,
    )


def _steer_label(text: str, refs: tuple[Any, ...]) -> str:
    if text:
        return text
    return "[附件: " + ", ".join(r.filename for r in refs) + "]"


async def _steer_running(
    deps: HttpDaemonDeps,
    *,
    tk: str,
    text: str,
    refs: tuple[Any, ...],
) -> Response:
    assert deps.scheduler is not None
    steer_text = _steer_label(text, refs)
    res = await deps.scheduler.apply_control(
        ControlAction(
            action=ControlActionKind.STEER,
            thread_key=tk,
            source="web",
            actor_id="web_owner",
            text=steer_text,
        )
    )
    return JSONResponse(
        {
            "ok": res["ok"],
            "steered": True,
            "task_id": res.get("task_id", ""),
            "text": steer_text,
        }
    )


async def _emit_resume_echo(
    deps: HttpDaemonDeps, task: TaskRecord, *, tk: str, text: str
) -> None:
    if deps.event_bus is None:
        return
    await deps.event_bus.emit(
        thread_key=tk,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist=str(task.specialist),
        kind="state_sync",
        payload={
            "state": StateSyncState.STEERED,
            "source": "web",
            "text": text,
        },
    )


async def _dispatch_web_message(
    deps: HttpDaemonDeps, tk: str, payload: Mapping[str, Any]
) -> Response:
    assert deps.scheduler is not None
    text = _str_field(payload, "text")
    refs, attachment_error = _resolve_message_attachments(
        deps, text, payload.get("attachment_ids")
    )
    if attachment_error is not None:
        return attachment_error
    active = (
        await deps.ledger.get_active_task(tk)
        if deps.ledger is not None
        else None
    )
    if active is not None and active.status in (
        TaskStatus.QUEUED,
        TaskStatus.RUNNING,
    ):
        return await _steer_running(deps, tk=tk, text=text, refs=refs)
    if active is not None and active.status == TaskStatus.NEED_DECISION:
        envelope = _web_envelope(tk=tk, text=text, refs=refs, payload=payload)
        tid = await deps.scheduler.ingest(envelope)
        if tid != active.task_id:
            return JSONResponse({"ok": True, "task_id": tid, "steered": False})
        label = _steer_label(text, refs)
        await _emit_resume_echo(deps, active, tk=tk, text=label)
        return JSONResponse(
            {"ok": True, "task_id": tid, "steered": True, "text": label}
        )
    envelope = _web_envelope(tk=tk, text=text, refs=refs, payload=payload)
    tid = await deps.scheduler.ingest(envelope)
    return JSONResponse({"ok": True, "task_id": tid, "steered": False})


class ClientThreadApi:
    """Authenticated thread listing, history, message, control, and SSE routes."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps

    async def list_threads(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse({"threads": []})
        src = request.query_params.get("source") or None
        inc = request.query_params.get("include_archived") in ("1", "true")
        query = request.query_params.get("q") or None
        rows = await deps.ledger.list_threads(
            source=src, include_archived=inc, query=query
        )
        titles = await deps.ledger.first_prompts_for_threads(
            [r.thread_key for r in rows]
        )
        return JSONResponse(
            {
                "threads": [
                    _thread_wire_dict(r, titles.get(r.thread_key, ""))
                    for r in rows
                ]
            }
        )

    async def get_history(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse({"events": [], "turns": []})
        tk = str(request.path_params["thread_key"])
        after = _parse_after_seq(request)
        evs = await _read_history_events(deps.ledger, tk, after_seq=after)
        tasks = await deps.ledger.list_tasks_for_thread(tk)
        visible = {e.task_id for e in evs} if after else None
        return JSONResponse(
            {
                "events": [_event_wire_dict(e) for e in evs],
                "turns": [
                    _turn_wire_dict(t)
                    for t in tasks
                    if t.kind == TaskKind.INGRESS
                    and (visible is None or t.task_id in visible)
                ],
            }
        )

    async def post_message(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.scheduler is None:
            return JSONResponse(
                {"error": ERR_SCHEDULER_UNAVAILABLE}, status_code=503
            )
        payload, ok = _parse_json_object(await request.body())
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        return await _dispatch_web_message(
            deps, str(request.path_params["thread_key"]), payload
        )

    async def post_control(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.scheduler is None:
            return JSONResponse(
                {"error": ERR_SCHEDULER_UNAVAILABLE}, status_code=503
            )
        payload, ok = _parse_json_object(await request.body())
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        try:
            kind = ControlActionKind(_str_field(payload, "action").lower())
        except ValueError:
            return JSONResponse({"error": "invalid_action"}, status_code=400)
        res = await deps.scheduler.apply_control(
            ControlAction(
                action=kind,
                thread_key=str(request.path_params["thread_key"]),
                source="web",
                actor_id="web_owner",
                text=_str_field(payload, "text"),
                approval_id=_str_field(payload, "approval_id"),
                decision=_str_field(payload, "decision"),
            )
        )
        return JSONResponse(res)

    async def stream_events(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.event_bus is None:
            return JSONResponse(
                {"error": "event_bus_not_configured"}, status_code=503
            )
        tk = str(request.path_params["thread_key"])
        after = _parse_after_seq(request)
        raw_lim = request.query_params.get("limit", "")
        lim = _parse_ascii_uint(raw_lim) or 0
        return StreamingResponse(
            _sse_event_stream(
                deps.event_bus, request, tk, after_seq=after, max_events=lim
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": CACHE_NO_CACHE,
                "X-Accel-Buffering": "no",
            },
        )

    def routes(self) -> list[Route]:
        return [
            Route("/api/threads", self.list_threads, methods=["GET"]),
            Route(
                "/api/threads/{thread_key:path}/history",
                self.get_history,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/messages",
                self.post_message,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/control",
                self.post_control,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/events",
                self.stream_events,
                methods=["GET"],
            ),
        ]
