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
    DispatchMode,
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SpeakerContext,
    TaskKind,
    TaskStatus,
)
from .http_auth import _require_web_auth
from .http_errors import (
    CACHE_NO_CACHE,
    ERR_ATTACHMENTS_UNAVAILABLE,
    ERR_INVALID_JSON,
)
from .http_sse import (
    _event_wire_dict,
    _parse_after_seq,
    _read_history_events,
    _sse_event_stream,
)
from .webhook_ingress import (
    _parse_ascii_uint,
    _parse_json_object,
    _str_field,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .contracts import OutputEvent
    from .db import NikaLedger
    from .http_app import HttpDaemonDeps
    from .ledger_records import TaskRecord


def _turn_wire_dict(task: Any) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "session_id": task.session_id,
        "prompt": task.prompt,
        "specialist": str(task.specialist),
        "created_at": task.created_at,
        "status": task.status.value,
    }


def _thread_wire_dict(row: Any, title: str) -> dict[str, Any]:
    return {
        "thread_key": row.thread_key,
        "title": title,
        "source": row.source,
        "workspace": row.workspace,
        "active_task_id": row.active_task_id,
        "last_specialist": row.last_specialist,
        "focus_specialist": row.focus_specialist,
        "archived_at": row.archived_at,
        "updated_at": row.updated_at,
    }


def _resolve_attachment_refs(
    deps: HttpDaemonDeps, raw_ids: Any
) -> tuple[Any, ...]:
    if deps.attachments is None or not isinstance(raw_ids, list):
        return ()
    out = []
    for aid in raw_ids:
        ref = deps.attachments.get_ref(str(aid))
        if ref is not None:
            out.append(ref)
    return tuple(out)


def _resolve_message_attachments(
    deps: HttpDaemonDeps, text: str, raw_ids: Any
) -> tuple[tuple[Any, ...], Response | None]:
    if raw_ids is not None and not isinstance(raw_ids, list):
        return (), JSONResponse(
            {"error": "invalid_attachment_ids"}, status_code=400
        )
    if raw_ids and deps.attachments is None:
        return (), JSONResponse(
            {"error": ERR_ATTACHMENTS_UNAVAILABLE}, status_code=503
        )
    refs = _resolve_attachment_refs(deps, raw_ids)
    if isinstance(raw_ids, list) and len(refs) != len(raw_ids):
        return (), JSONResponse(
            {"error": "attachment_not_found"}, status_code=404
        )
    if not text and not refs:
        return (), JSONResponse({"error": "empty_message"}, status_code=400)
    return refs, None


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
    if (
        deps.scheduler.dispatch_mode != DispatchMode.ORCHESTRATE
        and active is not None
        and active.status in (
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
        )
    ):
        steer_text = text or (
            "[附件: " + ", ".join(r.filename for r in refs) + "]"
        )
        res = await deps.scheduler.apply_control(
            ControlAction(
                action=ControlActionKind.STEER,
                thread_key=tk,
                source="web",
                actor_id="web_owner",
                text=steer_text,
            )
        )
        return JSONResponse({"ok": res["ok"], "steered": True})
    envelope = _web_envelope(tk=tk, text=text, refs=refs, payload=payload)
    if deps.scheduler.dispatch_mode == DispatchMode.ORCHESTRATE:
        outcome = await deps.scheduler.ingest_with_outcome(envelope)
        return JSONResponse(
            {
                "ok": True,
                "task_id": outcome.task_id,
                "steered": outcome.steered,
            }
        )
    tid = await deps.scheduler.ingest(envelope)
    return JSONResponse({"ok": True, "task_id": tid, "steered": False})


def _agent_wire_dict(task: TaskRecord, focus: str) -> dict[str, Any]:
    return {
        "specialist": str(task.specialist),
        "session_id": task.session_id,
        "task_id": task.task_id,
        "status": task.status.value,
        "focused": str(task.specialist) == focus,
    }


async def _card_agents_payload(
    ledger: NikaLedger, *, tk: str, focus: str
) -> list[dict[str, Any]]:
    card_agents = await ledger.get_card_agents(tk)
    agents = [_agent_wire_dict(t, focus) for t in card_agents]
    if focus not in {a["specialist"] for a in agents}:
        agents.append(
            {
                "specialist": focus,
                "session_id": "",
                "task_id": "",
                "status": "idle",
                "focused": True,
            }
        )
    return agents


def _visible_turn_dicts(
    tasks: Sequence[TaskRecord],
    evs: Sequence[OutputEvent],
    *,
    after: int,
    orchestrate: bool,
) -> list[dict[str, Any]]:
    visible = {e.task_id for e in evs} if after else None
    kinds = (
        {TaskKind.INGRESS, TaskKind.DISPATCH}
        if orchestrate
        else {TaskKind.INGRESS}
    )
    return [
        _turn_wire_dict(t)
        for t in tasks
        if t.kind in kinds and (visible is None or t.task_id in visible)
    ]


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
        rows = await deps.ledger.list_threads(source=src, include_archived=inc)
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
            return JSONResponse(
                {
                    "events": [],
                    "turns": [],
                    "agents": [],
                    "focus_specialist": "main",
                    "dispatch_mode": DispatchMode.HANDOFF,
                }
            )
        tk = str(request.path_params["thread_key"])
        after = _parse_after_seq(request)
        evs = await _read_history_events(deps.ledger, tk, after_seq=after)
        thread = await deps.ledger.get_thread(tk)
        focus = thread.focus_specialist if thread is not None else "main"
        agents = await _card_agents_payload(deps.ledger, tk=tk, focus=focus)
        mode = (
            deps.scheduler.dispatch_mode
            if deps.scheduler is not None
            else DispatchMode.HANDOFF
        )
        turns = _visible_turn_dicts(
            await deps.ledger.list_tasks_for_thread(tk),
            evs,
            after=after,
            orchestrate=mode == DispatchMode.ORCHESTRATE,
        )
        return JSONResponse(
            {
                "events": [_event_wire_dict(e) for e in evs],
                "turns": turns,
                "agents": agents,
                "focus_specialist": focus,
                "dispatch_mode": mode,
            }
        )

    async def post_message(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.scheduler is None:
            return JSONResponse(
                {"error": "scheduler_unavailable"}, status_code=503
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
                {"error": "scheduler_unavailable"}, status_code=503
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
                target=_str_field(payload, "target"),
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
