"""Authenticated thread listing, history, message, control, and SSE APIs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import struct
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nextloop import utc_now
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from nika.contracts import (
    QUEUE_TOMBSTONE_MARKERS,
    BtwBusyError,
    BtwClosedError,
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SpeakerContext,
    TaskKind,
    TaskStatus,
    is_btw_prompt,
    normalize_requested_device,
)
from nika.core.attachments import (
    _IMAGE_HEADER_PROBE_LIMIT,
    AttachmentStore,
    probe_image_dimensions,
)
from nika.core.context_meter import (
    CONTEXT_METERS,
    DEFAULT_METER_RESERVE,
    DEFAULT_METER_WINDOW,
    empty_snapshot,
)
from nika.core.history_boundary import (
    ForkBoundaryError,
    ForkBusyError,
    ForkNotFoundError,
    ForkValidationError,
)
from nika.core.wish_mode import WISH_SPECIALIST
from nika.error_view import redact_display_text
from nika.im.webhook_ingress import (
    _parse_ascii_uint,
    _parse_json_object,
    _read_bounded_body,
    _str_field,
)
from nika.runtime.btw_mode import BtwHandle
from nika.runtime.dispatch_view import (
    _AGENT_QUEUE_LIMIT,
    _is_hidden_spec,
    build_card_agents,
    build_dispatch_board,
    dispatch_preview,
    recover_dispatch_brief,
)
from nika.runtime.events import _SSE_REPLAY_PAGE_SIZE, _clip, _event_wire_dict
from nika.runtime.fork_ops import (
    _ATT_ID_RE,
    _MAX_IDEMPOTENCY_KEY_CHARS,
    check_regenerate_binding,
    fork_thread,
)
from nika.runtime.history_view import (
    HISTORY_TURN_WINDOW,
    merge_windowed_events,
    select_tail_turn_ids,
    select_turn_window,
    uncached_window_task_ids,
)
from nika.runtime.message_context import sender_kind
from nika.skills.packs import is_hidden_specialist
from nika.storage.ledger_records import (
    ThreadActivity,
    _row_to_output,
    _row_to_thread,
    display_thread_title,
    redacted_auto_title,
    task_prompt_preview,
)
from nika.storage.search_index import (
    SEARCH_KINDS,
    _escape_like,
)
from nika.storage.turn_projection_store import (
    read_incremental_sync,
    read_older_open_tasks_sync,
    read_projected_window_sync,
    read_task_rev_sync,
)
from nika.timing import observe
from nika.workspace.device_link import DeviceDirectory

from .http_auth import _require_web_auth
from .http_errors import (
    CACHE_NO_CACHE,
    ERR_ATTACHMENTS_UNAVAILABLE,
    ERR_INVALID_JSON,
)
from .http_model_api import _resolve_model_router
from .http_sse import (
    _global_sse_event_stream,
    _parse_after_seq,
    _sse_event_stream,
)

_MAX_CLIENT_JSON_BYTES = 1_048_576
_SPECIALIST_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_REGEN_LOCK_MAX = 256
logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nika.contracts import OutputEvent
    from nika.storage.db import NikaLedger
    from nika.storage.ledger_records import TaskRecord, ThreadGroupRecord

    from .http_app import HttpDaemonDeps


def _split_trailing_attachments(prompt: str) -> tuple[str, str]:
    """Split body text and trailing [Attachments] block (multiline-safe)."""
    stripped = prompt.rstrip()
    marker = "\n\n[Attachments]\n"
    idx = stripped.rfind(marker)
    if idx >= 0:
        return stripped[:idx].rstrip(), stripped[idx + 2 :]
    if stripped.startswith("[Attachments]\n"):
        return "", stripped
    return prompt, ""


def _prompt_is_truncated(task: Any, limit: int) -> bool:
    if task.kind == TaskKind.CONSULT:
        return len(task_prompt_preview(task, limit=limit + 2)) > limit + 1
    return len(str(task.prompt).strip()) > limit


def _prompt_attachment_ids(prompt: str) -> list[str]:
    """Extract deduplicated attachment IDs from a trailing [Attachments] block."""
    if "[Attachments]" not in prompt:
        return []
    _, raw_att_block = _split_trailing_attachments(prompt)
    if not raw_att_block:
        return []
    return list(dict.fromkeys(_ATT_ID_RE.findall(raw_att_block)))


@lru_cache(maxsize=256)
def _probe_attachment_dims(
    root: str, local_path: str, size_bytes: int
) -> tuple[int, int] | None:
    """Read bounded image headers once per immutable attachment (O(1) cached)."""
    del size_bytes
    base = Path(root).resolve()
    try:
        target = (base / local_path).resolve()
        with target.open("rb") as fh:
            head = (
                fh.read(_IMAGE_HEADER_PROBE_LIMIT)
                if base in target.parents
                else b""
            )
        return probe_image_dimensions(head) if head else None
    except (OSError, ValueError, struct.error):
        return None


def _resolve_turns_attachments(
    store: AttachmentStore, tasks: Sequence[TaskRecord]
) -> dict[str, list[dict[str, Any]]]:
    """Batch-resolve turn attachment metadata in O(attachments), no SQL queries."""
    out: dict[str, list[dict[str, Any]]] = {}
    root = str(store.root)
    for task in tasks:
        ids = _prompt_attachment_ids(str(task.prompt or ""))
        if not ids:
            continue
        items: list[dict[str, Any]] = []
        for aid in ids:
            ref = store.get_ref(aid)
            if ref is None:
                continue
            entry: dict[str, Any] = {
                "attachment_id": ref.attachment_id,
                "id": ref.attachment_id,
                "filename": redact_display_text(ref.filename),
                "mime_type": ref.mime_type,
                "url": f"/api/attachments/{ref.attachment_id}",
            }
            if ref.kind == "image":
                dims = _probe_attachment_dims(
                    root, ref.local_path, ref.size_bytes
                )
                if dims is not None:
                    entry["width"], entry["height"] = dims
            items.append(entry)
        if items:
            out[task.task_id] = items
    return out


def _turn_wire_dict(
    task: Any,
    *,
    started: Mapping[str, Any] | None = None,
    parent_specialist: str = "",
    started_at: str = "",
    first_seq: int | None = None,
    last_seq: int | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    limit = 2000 if task.kind == TaskKind.INGRESS else 800
    prompt_truncated = _prompt_is_truncated(task, limit)
    summary = redact_display_text(str(task.summary or "").strip()[:512])[:400]
    sender_spec = parent_specialist
    persisted_dispatch: Mapping[str, Any] | None = None
    if started is not None:
        sender_spec = str(started.get("sender_specialist") or "") or sender_spec
        raw_d = started.get("dispatch")
        if isinstance(raw_d, Mapping):
            persisted_dispatch = raw_d
    out: dict[str, Any] = {
        "task_id": task.task_id,
        "session_id": task.session_id,
        "kind": task.kind.value,
        "sender": sender_kind(task).value,
        "sender_specialist": sender_spec,
        "prompt": redact_display_text(task_prompt_preview(task, limit=limit)),
        "prompt_truncated": prompt_truncated,
        "specialist": str(task.specialist),
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "status": task.status.value,
        "parent_task_id": task.parent_task_id or "",
        "origin_event_id": task.origin_event_id or "",
        "origin_call_id": task.origin_call_id or "",
        "report_status": (
            task.report_status.value if task.report_status else ""
        ),
        "summary_preview": summary,
        "first_seq": first_seq,
        "last_seq": last_seq,
    }
    if started_at:
        out["started_at"] = started_at
    if attachments:
        out["attachments"] = [dict(item) for item in attachments]
    if (
        task.status == TaskStatus.FAILED
        and task.summary in QUEUE_TOMBSTONE_MARKERS
    ):
        out["queue_state"] = task.summary
    if task.kind == TaskKind.DISPATCH:
        out["dispatch"] = (
            dict(persisted_dispatch)
            if persisted_dispatch is not None
            else dispatch_preview(
                task.prompt,
                mode="async" if task.async_wait else "sync",
                truncated=prompt_truncated,
            )
        )
    return out



def _queue_counts(tasks: Sequence[TaskRecord]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in tasks:
        if t.status == TaskStatus.QUEUED and t.kind == TaskKind.INGRESS:
            key = str(t.specialist)
            counts[key] = counts.get(key, 0) + 1
    return counts


def _parse_iso_bound(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _thread_activity_wire(
    activity: ThreadActivity | None,
) -> dict[str, Any]:
    act = activity or ThreadActivity()
    state = act.state
    return {
        "activity_state": state,
        "running_count": act.running,
        "queued_count": act.queued,
        "waiting_count": act.waiting,
        "has_waiting": act.waiting > 0,
        "running_specs": list(act.running_specs),
    }


def _board_activity_wire(activity: ThreadActivity | None) -> dict[str, Any]:
    act = activity or ThreadActivity()
    return {
        "running": act.running,
        "queued": act.queued,
        "waiting": act.waiting,
        "specs": list(act.running_specs),
    }


def _auto_title_sync(conn: Any, thread: Any) -> str:
    """First-prompt auto title for history payloads (list parity).

    `/api/threads` derives the row title from the thread's first ingress
    prompt. History responses must use the same source, otherwise a clicked
    session falls back to its `web:<ts>` key and overwrites the sidebar row.
    """
    if thread is None or thread.custom_title:
        return ""
    first = conn.execute(
        "SELECT prompt FROM tasks WHERE thread_key = ? "
        "AND kind = 'ingress' ORDER BY created_at ASC, rowid ASC LIMIT 1",
        (thread.thread_key,),
    ).fetchone()
    if first is None:
        return ""
    return redacted_auto_title(str(first["prompt"] or ""))


def _thread_wire_dict(
    row: Any,
    auto_title: str,
    activity: ThreadActivity | None = None,
) -> dict[str, Any]:
    return {
        "thread_key": row.thread_key,
        "title": display_thread_title(row, auto_title) or row.thread_key,
        "custom_title": row.custom_title,
        "source": row.source,
        "workspace": row.workspace,
        "device": getattr(row, "device", "local") or "local",
        "active_task_id": row.active_task_id,
        "last_specialist": row.last_specialist,
        "focus_specialist": row.focus_specialist,
        "archived_at": row.archived_at,
        "updated_at": row.updated_at,
        "group_id": row.group_id,
        "sort_order": row.sort_order,
        "forked_from_thread_key": getattr(row, "forked_from_thread_key", None),
        **_thread_activity_wire(activity),
    }


def _group_wire_dict(row: ThreadGroupRecord) -> dict[str, Any]:
    return {
        "group_id": row.group_id,
        "name": row.name,
        "sort_order": row.sort_order,
        "collapsed": row.collapsed,
        "created_at": row.created_at,
        "thread_count": row.thread_count,
        "active_count": row.active_count,
        "total_count": row.total_count,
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
    from nika.core.attachments import format_attachments_block

    att_block = format_attachments_block(refs)
    prompt = "\n\n".join(p for p in (text.strip(), att_block) if p) or "[附件]"
    mode = _str_field(payload, "send_mode").lower() or "auto"
    if mode not in ("auto", "steer", "queue"):
        mode = "auto"
    client_req = _str_field(payload, "client_request_id")
    event_id = (
        f"web:{tk}:{client_req}" if client_req else f"web:{tk}:{time.time_ns()}"
    )
    return IngressEnvelope(
        event_id=event_id,
        source=IngressSource.WEB,
        thread_key=tk,
        prompt=prompt,
        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        actor_id="web_owner",
        speaker=SpeakerContext(actor_id="web_owner", is_owner=True),
        attachments=refs,
        requested_specialist=_str_field(payload, "specialist") or None,
        requested_workspace=_str_field(payload, "workspace") or None,
        requested_device=normalize_requested_device(payload.get("device")),
        send_mode=mode,
    )


def _workspace_syntax_error(raw: Any) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        return "workspace must be a string"
    cleaned = raw.strip()
    if not cleaned:
        return None
    if (
        len(cleaned) > 1024
        or "\x00" in cleaned
        or any(ord(c) < 32 or ord(c) == 127 for c in cleaned)
        or ".." in cleaned.replace("\\", "/").split("/")
    ):
        return "workspace_outside_roots"
    return None


async def _btw_sse_stream(
    request: Request, handle: BtwHandle
) -> AsyncIterator[bytes]:
    try:
        while not await request.is_disconnected():
            try:
                item = await asyncio.wait_for(handle.events.get(), timeout=1.0)
            except TimeoutError:
                yield b": ping\n\n"
                continue
            if item is None:
                break
            event = str(item.get("event") or "message")
            payload = json.dumps(item, ensure_ascii=False)
            yield f"event: {event}\ndata: {payload}\n\n".encode()
    finally:
        handle.cancel()


async def _dispatch_web_message(
    deps: HttpDaemonDeps,
    tk: str,
    payload: Mapping[str, Any],
    *,
    devices: DeviceDirectory | None = None,
) -> Response:
    assert deps.scheduler is not None
    raw_req = payload.get("client_request_id")
    if raw_req is not None and not isinstance(raw_req, str):
        return JSONResponse(
            {"error": "invalid_client_request_id"}, status_code=400
        )
    client_req = _str_field(payload, "client_request_id")
    if client_req and (
        len(client_req) > _MAX_IDEMPOTENCY_KEY_CHARS
        or any(ch.isspace() for ch in client_req)
    ):
        return JSONResponse(
            {"error": "invalid_client_request_id"}, status_code=400
        )
    text = _str_field(payload, "text")
    stripped = text.strip()
    if stripped == "/rewind" or stripped.startswith("/rewind "):
        if deps.ledger is None:
            return JSONResponse(
                {"error": "rewind_unavailable"}, status_code=503
            )
        from nika.runtime.rewind_command import handle_rewind_command

        reply = await handle_rewind_command(
            stripped,
            ledger=deps.ledger,
            thread_key=tk,
            store=deps.scheduler._deps.store,
            scheduler=deps.scheduler,
        )
        return JSONResponse({"ok": True, "rewind": True, "text": reply})
    if is_btw_prompt(text):
        return JSONResponse({"error": "use_btw_endpoint"}, status_code=400)
    refs, attachment_error = _resolve_message_attachments(
        deps, text, payload.get("attachment_ids")
    )
    if attachment_error is not None:
        return attachment_error
    try:
        normalize_requested_device(payload.get("device"))
    except ValueError:
        return JSONResponse({"error": "invalid_device"}, status_code=400)
    if _workspace_syntax_error(payload.get("workspace")) is not None:
        return JSONResponse({"error": "invalid_workspace"}, status_code=400)
    # Offline remote devices fail closed at `bash` execution time; plain chat
    # messages must still ingest and queue normally.
    envelope = _web_envelope(tk=tk, text=text, refs=refs, payload=payload)
    outcome = await deps.scheduler.ingest_with_outcome(envelope)
    return JSONResponse(
        {
            "ok": True,
            "task_id": outcome.task_id,
            "steered": outcome.steered,
            "queued": outcome.queued,
            "duplicate": outcome.duplicate,
            "text": redact_display_text(envelope.prompt),
        }
    )


def _hidden_specs(packs: Mapping[Any, Any] | None) -> frozenset[str]:
    return frozenset(
        str(k) for k in (packs or {}) if is_hidden_specialist(packs, str(k))
    )


async def _card_agents_payload(
    ledger: NikaLedger,
    *,
    tk: str,
    focus: str,
    packs: Mapping[Any, Any] | None = None,
    prefetched_card_agents: Sequence[Any] | None = None,
    prefetched_queues: Mapping[str, Sequence[Any]] | None = None,
) -> list[dict[str, Any]]:
    return await build_card_agents(
        ledger,
        tk,
        focus=focus,
        hidden_specialists=_hidden_specs(packs),
        prefetched_card_agents=prefetched_card_agents,
        prefetched_queues=prefetched_queues,
    )


def _visible_turn_dicts(
    tasks: Sequence[TaskRecord],
    evs: Sequence[OutputEvent],
    *,
    after: int,
) -> list[dict[str, Any]]:
    visible = {e.task_id for e in evs} if after else None
    kinds = {TaskKind.INGRESS, TaskKind.DISPATCH, TaskKind.CONSULT}
    return [
        _turn_wire_dict(t)
        for t in tasks
        if t.kind in kinds and (visible is None or t.task_id in visible)
    ]


def _hydrate_wire_turn_attachments(
    store: AttachmentStore | None,
    conn: Any,
    tk: str,
    turns: list[dict[str, Any]],
) -> None:
    """Attach PR #164 attachment metadata to projected wire turns when present."""
    if store is None or not turns:
        return
    rows = conn.execute(
        "SELECT task_id, prompt FROM tasks "
        "WHERE thread_key = ? AND prompt LIKE '%[Attachments]%'",
        (tk,),
    ).fetchall()
    if not rows:
        return
    from types import SimpleNamespace

    by_id = {str(t.get("task_id") or ""): t for t in turns}
    stubs = [
        SimpleNamespace(task_id=str(r["task_id"]), prompt=str(r["prompt"] or ""))
        for r in rows
        if str(r["task_id"]) in by_id
    ]
    if not stubs:
        return
    resolved = _resolve_turns_attachments(store, stubs)  # type: ignore[arg-type]
    for tid, items in resolved.items():
        if items and tid in by_id:
            by_id[tid]["attachments"] = items


class ClientThreadApi:
    """Authenticated thread listing, history, message, control, and SSE routes."""

    def __init__(
        self,
        deps: HttpDaemonDeps,
        *,
        devices: DeviceDirectory | None = None,
    ) -> None:
        self._deps = deps
        self._devices = devices or DeviceDirectory(deps.device_link)
        self._regen_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()

    def _regen_lock(self, key: str) -> asyncio.Lock:
        lock = self._regen_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._regen_locks[key] = lock
        self._regen_locks.move_to_end(key)
        while len(self._regen_locks) > _REGEN_LOCK_MAX:
            old_key, old_lock = self._regen_locks.popitem(last=False)
            if not old_lock.locked():
                continue
            self._regen_locks[old_key] = old_lock
            self._regen_locks.move_to_end(old_key)
            break
        return lock

    async def list_threads(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse({"threads": []})
        ledger = deps.ledger
        if request.query_params.get("fields") == "activity":
            (
                activity_seq,
                (activity_map, group_active),
            ) = await ledger.read_snapshot(
                lambda conn, _seq: ledger._read_open_activity_sync(conn)
            )
            return JSONResponse(
                {
                    "epoch": ledger.get_db_epoch(),
                    "activity_seq": activity_seq,
                    "activity": {
                        tk: _thread_activity_wire(act)
                        for tk, act in activity_map.items()
                    },
                    "group_active": group_active,
                },
                headers={"Cache-Control": CACHE_NO_CACHE},
            )
        src = request.query_params.get("source") or None
        inc = request.query_params.get("include_archived") in ("1", "true")
        query = request.query_params.get("q") or None
        gid = request.query_params.get("group_id") or None
        raw_limit = _parse_ascii_uint(request.query_params.get("limit", ""))
        limit = min(raw_limit, 200) if raw_limit else 50
        ungrouped_after = request.query_params.get("ungrouped_after") or None
        (
            activity_seq,
            rows,
            groups,
            activity_map,
            group_active,
            titles,
        ) = await ledger.list_threads_snapshot(
            source=src,
            include_archived=inc,
            query=query,
            group_id=gid,
            limit=limit,
            ungrouped_after=ungrouped_after,
        )
        wire_groups = []
        for g in groups:
            gd = _group_wire_dict(g)
            gd["active_count"] = group_active.get(g.group_id, 0)
            wire_groups.append(gd)
        return JSONResponse(
            {
                "epoch": ledger.get_db_epoch(),
                "activity_seq": activity_seq,
                "threads": [
                    _thread_wire_dict(
                        r,
                        titles.get(r.thread_key, ""),
                        activity_map.get(r.thread_key),
                    )
                    for r in rows
                ],
                "groups": wire_groups,
            }
        )

    @staticmethod
    def _parse_search_time(raw: str, *, end_of_day: bool = False) -> str:
        val = raw.strip()
        if not val:
            return ""
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
            suffix = "T23:59:59+08:00" if end_of_day else "T00:00:00+08:00"
            dt = datetime.fromisoformat(val + suffix)
        else:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")

    async def _sync_attachment_index(self) -> None:
        deps = self._deps
        store = deps.attachments
        ledger = deps.ledger
        if store is None or ledger is None:
            return
        lock = getattr(store, "_index_lock", None)
        idx = getattr(store, "_index", None)
        if lock is None or not isinstance(idx, dict):
            return
        with lock:
            refs = list(idx.values())[:500]
        if not refs:
            return
        now = utc_now()
        rows = [
            (
                ref.attachment_id,
                ref.kind,
                ref.filename,
                ref.mime_type,
                int(ref.size_bytes or 0),
                getattr(ref, "created_at", "") or now,
            )
            for ref in refs
        ]

        def _insert_missing(conn: Any) -> None:
            existing = {
                str(r[0])
                for r in conn.execute(
                    "SELECT attachment_id FROM attachments_meta"
                ).fetchall()
            }
            missing = [r for r in rows if r[0] not in existing]
            if missing:
                conn.executemany(
                    "INSERT OR IGNORE INTO attachments_meta("
                    "attachment_id, session_id, thread_key, kind, filename, "
                    "mime_type, size_bytes, created_at"
                    ") VALUES (?, '', '', ?, ?, ?, ?, ?)",
                    missing,
                )

        await ledger._run_write(_insert_missing)

    async def _search_structured(
        self, kind: str, qp: Any, backlog: int
    ) -> JSONResponse:
        from nika.redaction import redact_secrets as _redact

        deps = self._deps
        assert deps.ledger is not None
        ledger = deps.ledger
        q = str(qp.get("q") or "").strip()[:200]
        tk = str(qp.get("thread_key") or "").strip()[:240]
        spec = str(qp.get("specialist") or "").strip()[:60]
        try:
            since = self._parse_search_time(str(qp.get("from") or ""))
            until = self._parse_search_time(
                str(qp.get("to") or ""), end_of_day=True
            )
        except ValueError:
            return JSONResponse({"error": "invalid_time"}, status_code=400)
        include_archived = str(
            qp.get("include_archived") or ""
        ).lower() in ("1", "true", "yes")
        try:
            limit = min(200, max(1, int(qp.get("limit") or "50")))
        except ValueError:
            return JSONResponse({"error": "invalid_limit"}, status_code=400)
        needle = f"%{_escape_like(q)}%"

        if kind == "approval":
            def _query_approvals(conn: Any) -> list[dict[str, Any]]:
                where = ["1=1"]
                params: list[Any] = []
                if q:
                    where.append(
                        "(a.summary LIKE ? ESCAPE '\\' "
                        "OR a.scope LIKE ? ESCAPE '\\' "
                        "OR a.actor LIKE ? ESCAPE '\\')"
                    )
                    params.extend([needle, needle, needle])
                if tk:
                    where.append("a.thread_key = ?")
                    params.append(tk)
                if since:
                    where.append("a.created_at >= ?")
                    params.append(since)
                if until:
                    where.append("a.created_at <= ?")
                    params.append(until)
                legacy_where = [
                    "t.granted_approval_scope != ''",
                    "NOT EXISTS (SELECT 1 FROM task_approvals x "
                    "WHERE x.task_id = t.task_id)",
                ]
                if tk:
                    legacy_where.append("t.thread_key = ?")
                    params.append(tk)
                if q:
                    legacy_where.append(
                        "(t.prompt LIKE ? ESCAPE '\\' "
                        "OR t.granted_approval_scope LIKE ? ESCAPE '\\')"
                    )
                    params.extend([needle, needle])
                if since:
                    legacy_where.append("t.updated_at >= ?")
                    params.append(since)
                if until:
                    legacy_where.append("t.updated_at <= ?")
                    params.append(until)
                sql = (
                    "SELECT a.approval_id AS id, a.task_id, a.thread_key, "
                    "a.action, a.actor, a.scope, a.summary, a.created_at, "
                    "COALESCE((SELECT t.specialist FROM tasks t "
                    "WHERE t.task_id = a.task_id), 'main') AS specialist, "
                    "COALESCE((SELECT t.workspace FROM threads t "
                    "WHERE t.thread_key = a.thread_key), '') AS workspace, "
                    "COALESCE((SELECT t.archived_at FROM threads t "
                    "WHERE t.thread_key = a.thread_key), '') AS archived_at "
                    "FROM task_approvals a WHERE "
                    + " AND ".join(where)
                    + " UNION ALL "
                    "SELECT 'legacy_' || t.task_id AS id, t.task_id, "
                    "t.thread_key, 'granted' AS action, '' AS actor, "
                    "t.granted_approval_scope AS scope, "
                    "substr(t.prompt, 1, 240) AS summary, "
                    "t.updated_at AS created_at, t.specialist, "
                    "COALESCE(th.workspace, '') AS workspace, "
                    "COALESCE(th.archived_at, '') AS archived_at "
                    "FROM tasks t LEFT JOIN threads th "
                    "ON th.thread_key = t.thread_key "
                    "WHERE " + " AND ".join(legacy_where)
                    + " ORDER BY created_at DESC LIMIT 300"
                )
                rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
                return rows

            rows = await ledger._read_fast(_query_approvals)
            hits = []
            for r in rows:
                if not include_archived and r.get("archived_at"):
                    continue
                if spec and r.get("specialist") != spec:
                    continue
                title = _redact(str(r.get("summary") or ""))[:120]
                scope = _redact(str(r.get("scope") or ""))
                hits.append(
                    {
                        "doc_id": 0,
                        "id": r["id"],
                        "thread_key": r["thread_key"],
                        "task_id": r["task_id"],
                        "session_id": "",
                        "source": "",
                        "specialist": r["specialist"],
                        "workspace": r.get("workspace") or "",
                        "kind": "approval",
                        "turn": 0,
                        "step": 0,
                        "event_seq": 0,
                        "occurred_at": r["created_at"],
                        "created_at": r["created_at"],
                        "truncated": 0,
                        "title": title,
                        "snippet": f"[{r['action']}] {scope} {title}".strip(),
                        "approval_action": r["action"],
                        "approval_actor": _redact(str(r.get("actor") or "")),
                    }
                )
                if len(hits) >= limit:
                    break
            return JSONResponse(
                {
                    "hits": hits,
                    "partial": False,
                    "reason": "",
                    "backlog": backlog,
                    "lagging": backlog >= 2000,
                },
                headers={"Cache-Control": CACHE_NO_CACHE},
            )

        await self._sync_attachment_index()
        att_type = str(qp.get("attachment_type") or "").strip().lower()

        def _query_attachments(conn: Any) -> list[dict[str, Any]]:
            where = ["1=1"]
            params: list[Any] = []
            if q:
                where.append(
                    "(a.filename LIKE ? ESCAPE '\\' "
                    "OR a.mime_type LIKE ? ESCAPE '\\' "
                    "OR a.attachment_id LIKE ? ESCAPE '\\')"
                )
                params.extend([needle, needle, needle])
            if att_type:
                if att_type == "code":
                    where.append("a.kind IN ('code','text','file')")
                else:
                    where.append("(a.kind = ? OR a.mime_type LIKE ?)")
                    params.extend([att_type, f"%{att_type}%"])
            if tk:
                where.append("(a.thread_key = ? OR a.session_id = ?)")
                params.extend([tk, tk])
            if since:
                where.append("a.created_at >= ?")
                params.append(since)
            if until:
                where.append("a.created_at <= ?")
                params.append(until)
            spec_sql = (
                "COALESCE((SELECT t.specialist FROM tasks t "
                "WHERE (a.session_id != '' AND t.session_id = a.session_id) "
                "OR (a.thread_key != '' AND t.thread_key = a.thread_key) "
                "ORDER BY t.created_at DESC LIMIT 1), 'main')"
            )
            if spec:
                where.append(f"{spec_sql} = ?")
                params.append(spec)
            sql = (
                "SELECT a.*, "
                "COALESCE((SELECT th.workspace FROM threads th "
                "WHERE th.thread_key = a.thread_key "
                "OR th.last_session_id = a.session_id LIMIT 1), '') "
                "AS workspace, "
                "COALESCE((SELECT th.thread_key FROM threads th "
                "WHERE th.thread_key = a.thread_key "
                "OR th.last_session_id = a.session_id LIMIT 1), '') "
                "AS resolved_thread, "
                "COALESCE((SELECT th.archived_at FROM threads th "
                "WHERE th.thread_key = a.thread_key "
                "OR th.last_session_id = a.session_id LIMIT 1), '') "
                "AS archived_at, "
                f"{spec_sql} AS specialist "
                "FROM attachments_meta a WHERE "
                + " AND ".join(where)
                + " ORDER BY a.created_at DESC LIMIT 300"
            )
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

        rows = await ledger._read_fast(_query_attachments)
        hits = []
        for r in rows:
            if not include_archived and r.get("archived_at"):
                continue
            fname = _redact(str(r.get("filename") or ""))
            hits.append(
                {
                    "doc_id": 0,
                    "id": r["attachment_id"],
                    "thread_key": (
                        r.get("thread_key")
                        or r.get("resolved_thread")
                        or ""
                    ),
                    "task_id": "",
                    "session_id": r.get("session_id") or "",
                    "source": "",
                    "specialist": r.get("specialist") or "main",
                    "workspace": r.get("workspace") or "",
                    "kind": "attachment",
                    "turn": 0,
                    "step": 0,
                    "event_seq": 0,
                    "occurred_at": r["created_at"],
                    "created_at": r["created_at"],
                    "truncated": 0,
                    "title": fname,
                    "snippet": (
                        f"[{r['kind']}] {fname} ({r['mime_type']}, "
                        f"{r['size_bytes']} B)"
                    ),
                    "attachment_id": r["attachment_id"],
                    "mime_type": r["mime_type"],
                    "url": f"/api/attachments/{r['attachment_id']}",
                }
            )
            if len(hits) >= limit:
                break
        return JSONResponse(
            {
                "hits": hits,
                "partial": False,
                "reason": "",
                "backlog": backlog,
                "lagging": backlog >= 2000,
            },
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    async def get_search(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        qp = request.query_params
        q = qp.get("q", "")
        thread_key = (qp.get("thread_key") or "").strip() or None
        if thread_key is not None and len(thread_key) > 256:
            return JSONResponse(
                {"error": "invalid_thread_key"}, status_code=400
            )
        specialist = (qp.get("specialist") or "").strip().lower() or None
        if specialist is not None and not _SPECIALIST_RE.match(specialist):
            return JSONResponse(
                {"error": "invalid_specialist"}, status_code=400
            )
        source = (qp.get("source") or "").strip() or None
        kind = (qp.get("kind") or "").strip() or None
        extended_kinds = {"approval", "attachment", "artifact", "error"}
        if kind is not None and kind not in SEARCH_KINDS | extended_kinds:
            return JSONResponse({"error": "invalid_kind"}, status_code=400)
        try:
            since = self._parse_search_time(qp.get("from") or "")
            until = self._parse_search_time(
                qp.get("to") or "", end_of_day=True
            )
        except ValueError:
            return JSONResponse({"error": "invalid_time"}, status_code=400)
        match_case = (qp.get("match_case") or "").lower() in (
            "1",
            "true",
            "yes",
        )
        include_archived = (qp.get("include_archived") or "").lower() in (
            "1",
            "true",
            "yes",
        )
        tool_name = (qp.get("tool_name") or "").strip()[:80]
        try:
            before_doc_id = int(qp.get("before_doc_id") or 0)
            limit = int(qp.get("limit") or 50)
        except ValueError:
            return JSONResponse(
                {"error": "invalid_pagination"}, status_code=400
            )
        if before_doc_id < 0 or limit < 1:
            return JSONResponse(
                {"error": "invalid_pagination"}, status_code=400
            )
        backlog_size = await deps.ledger.search_backlog_size()
        if backlog_size < 2000:
            await deps.ledger.index_search_backlog(max_rows=150)
            backlog_size = await deps.ledger.search_backlog_size()
        if kind in ("approval", "attachment"):
            return await self._search_structured(kind, qp, backlog_size)
        effective_kind = kind
        extra_filter: tuple[str, list[Any]] | None = None
        if kind == "artifact":
            effective_kind = "tool_call"
            extra_filter = (
                "d.content GLOB 'write\n*' OR d.content GLOB 'edit\n*' "
                "OR d.content GLOB 'wiki*\n*' "
                "OR d.content GLOB 'feishu_doc\n*' "
                "OR d.content GLOB 'lark_*\n*'",
                [],
            )
        elif kind == "error":
            effective_kind = None
            extra_filter = (
                "d.kind IN ('tool_result','final') AND ("
                "instr(lower(d.content), 'error') > 0 "
                "OR instr(d.content, 'Traceback') > 0 "
                "OR instr(lower(d.content), 'failed') > 0 "
                "OR instr(lower(d.content), 'exit_code') > 0)",
                [],
            )
        if tool_name:
            tn_sql = "d.content GLOB ?"
            tn_params = [f"{tool_name}\n*"]
            if extra_filter is not None:
                extra_filter = (
                    f"({extra_filter[0]}) AND {tn_sql}",
                    [*extra_filter[1], *tn_params],
                )
            else:
                extra_filter = (tn_sql, tn_params)
        raw_hits, partial, reason = await deps.ledger.search_messages(
            q,
            thread_key=thread_key,
            specialist=specialist,
            source=source,
            kind=effective_kind,
            since=since or None,
            until=until or None,
            match_case=match_case,
            before_doc_id=before_doc_id or None,
            limit=limit,
            with_reason=True,
            include_archived=include_archived,
            extra_filter=extra_filter,
        )
        threads_by_key = await deps.ledger.get_threads_by_keys(
            list(dict.fromkeys(h.thread_key for h in raw_hits))
        )
        rows = list(threads_by_key.values())
        visible_keys = {
            r.thread_key for r in rows if r.purged_at is None
        }
        workspace_by_tk = {
            r.thread_key: str(getattr(r, "workspace", "") or "")
            for r in rows
        }
        autos = await deps.ledger.first_prompts_for_threads(
            [r.thread_key for r in rows]
        )
        title_by_tk = {
            r.thread_key: (
                display_thread_title(
                    r, redacted_auto_title(autos.get(r.thread_key, ""))
                )
                or r.thread_key
            )
            for r in rows
        }
        hits = [
            {
                "doc_id": h.doc_id,
                "thread_key": h.thread_key,
                "task_id": h.task_id,
                "session_id": h.session_id,
                "source": h.source,
                "specialist": h.specialist,
                "workspace": workspace_by_tk.get(h.thread_key, ""),
                "thread_title": title_by_tk.get(h.thread_key, ""),
                "kind": h.kind,
                **(
                    {"search_category": kind}
                    if kind in ("error", "artifact")
                    else {}
                ),
                "turn": h.turn,
                "step": h.step,
                "event_seq": h.event_seq,
                "occurred_at": h.occurred_at,
                "truncated": int(h.truncated),
                "snippet": h.snippet,
            }
            for h in raw_hits
            if h.thread_key in visible_keys
        ]
        return JSONResponse(
            {
                "hits": hits,
                "partial": partial,
                "reason": reason,
                "backlog": backlog_size,
                "lagging": backlog_size >= 2000,
            },
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    @staticmethod
    def _parse_window_params(
        request: Request,
    ) -> tuple[int, int | None, str, bool, int, bool]:
        qp = request.query_params
        compact = qp.get("compact", "1") not in ("0", "false")
        raw_turn_limit = _parse_ascii_uint(qp.get("turn_limit", ""))
        raw_limit = (
            raw_turn_limit
            if raw_turn_limit is not None
            else _parse_ascii_uint(qp.get("limit", ""))
        )
        if not raw_limit:
            # turn_limit=0 previously degraded loadEarlier into an unbounded
            # full-card scan; compact history is always bounded. Raw compact=0
            # keeps 0 = full raw stream for offline inspection.
            turn_limit = (
                0 if (raw_limit == 0 and not compact) else HISTORY_TURN_WINDOW
            )
        else:
            turn_limit = min(raw_limit, 200) if compact else raw_limit
        raw_ord = qp.get("before_ordinal", "").strip()
        before_ordinal: int | None = None
        if raw_ord:
            parsed_ord = _parse_ascii_uint(raw_ord)
            if parsed_ord is not None:
                before_ordinal = parsed_ord
        before_turn = qp.get("before_turn", "").strip()
        include_panels = qp.get("include_panels", "0") in ("1", "true")
        after = _parse_after_seq(request)
        return (
            turn_limit,
            before_ordinal,
            before_turn,
            compact,
            after,
            include_panels,
        )

    def _history_cache_headers(
        self,
        request: Request,
        thread: Any,
        tk: str,
        params: tuple[int, int | None, str, bool, int, bool],
        task_rev: int = 0,
        db_epoch: str = "",
    ) -> dict[str, str]:
        turn_limit, before_ordinal, before_turn, compact, after, panels = params
        latest_seq = thread.last_output_seq if thread is not None else 0
        stamp = f"{thread.updated_at if thread is not None else ''}|rev:{task_rev}"
        read_seq = thread.last_read_seq if thread is not None else 0
        ledger = self._deps.ledger
        epoch = db_epoch or (ledger.get_db_epoch() if ledger is not None else "")
        workspace = (thread.workspace or "") if thread is not None else ""
        device = (thread.device or "local") if thread is not None else "local"
        thread_exists = int(thread is not None)
        thread_epoch = (thread.epoch if thread is not None else "") or ""
        exec_mode = (
            str(getattr(thread, "execution_mode", "") or "normal")
            if thread is not None
            else "normal"
        )
        etag_src = (
            f"v6|{epoch}|{tk}|{thread_epoch}|{latest_seq}|{stamp}|{after}|{int(compact)}"
            f"|{turn_limit}|{before_ordinal}|{before_turn}|{int(panels)}"
            f"|lr:{read_seq}|ws:{workspace}|dev:{device}|exists:{thread_exists}"
            f"|em:{exec_mode}|db:{epoch}"
        )
        etag = '"' + hashlib.sha256(etag_src.encode()).hexdigest()[:20] + '"'
        return {"ETag": etag, "Cache-Control": "private, no-cache"}

    async def _turns_with_started(
        self,
        tk: str,
        selected: Sequence[TaskRecord],
        all_tasks: Sequence[TaskRecord],
        evs: Sequence[Any],
        *,
        prefetched_seq_ranges: Mapping[str, tuple[int, int]] | None = None,
        prefetched_started_map: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        assert self._deps.ledger is not None
        seq_ranges = (
            dict(prefetched_seq_ranges)
            if prefetched_seq_ranges is not None
            else await self._deps.ledger.task_output_seq_ranges(
                tk, [t.task_id for t in selected]
            )
        )
        by_id = {t.task_id: t for t in all_tasks}
        started_map: dict[str, Any] = (
            dict(prefetched_started_map)
            if prefetched_started_map is not None
            else {
                str(e.task_id): e.payload
                for e in evs
                if getattr(e, "kind", "") == "task_started"
            }
        )
        missing = [
            t.task_id
            for t in selected
            if t.kind == TaskKind.DISPATCH and t.task_id not in started_map
        ]
        if missing:
            started_map.update(
                await self._deps.ledger.get_task_started_map(tk, missing)
            )
        running_at: dict[str, str] = {}
        for e in evs:
            payload = getattr(e, "payload", None)
            if (
                getattr(e, "kind", "") == "state_sync"
                and isinstance(payload, Mapping)
                and payload.get("state") == "running"
            ):
                tid = str(getattr(e, "task_id", "") or "")
                if tid and tid not in running_at:
                    running_at[tid] = str(
                        payload.get("started_at")
                        or getattr(e, "created_at", "")
                        or ""
                    )
        attachments_by_task: dict[str, list[dict[str, Any]]] = {}
        att_store = self._deps.attachments
        if att_store is not None and any(
            "[Attachments]" in str(t.prompt or "") for t in selected
        ):
            attachments_by_task = await asyncio.to_thread(
                _resolve_turns_attachments, att_store, selected
            )
        return [
            _turn_wire_dict(
                t,
                started=started_map.get(t.task_id),
                attachments=attachments_by_task.get(t.task_id),
                parent_specialist=(
                    str(by_id[t.parent_task_id].specialist)
                    if t.parent_task_id and t.parent_task_id in by_id
                    else ""
                ),
                started_at=running_at.get(t.task_id, ""),
                first_seq=(
                    seq_ranges[t.task_id][0]
                    if t.task_id in seq_ranges
                    else None
                ),
                last_seq=(
                    seq_ranges[t.task_id][1]
                    if t.task_id in seq_ranges
                    else None
                ),
            )
            for t in selected
        ]

    @staticmethod
    def _history_seq_ranges_sync(
        ledger: NikaLedger, conn: Any, tk: str, task_ids: Sequence[str]
    ) -> dict[str, tuple[int, int]]:
        ids = [str(tid) for tid in dict.fromkeys(task_ids) if tid]
        out: dict[str, tuple[int, int]] = {}
        for start in range(0, len(ids), 200):
            rows = ledger._read_seq_ranges_chunk_sync(
                conn, tk, ids[start : start + 200]
            )
            ledger._collect_seq_ranges(rows, out)
        return out

    @staticmethod
    def _read_turn_window_sync(
        ledger: NikaLedger,
        conn: Any,
        tk: str,
        tasks: Sequence[TaskRecord],
        *,
        after: int,
        compact: bool,
        turn_limit: int,
        before_turn: str,
    ) -> dict[str, Any]:
        kinds = {TaskKind.INGRESS, TaskKind.DISPATCH, TaskKind.CONSULT}
        if after or not compact:
            raw_evs: list[Any] = []
            cursor = after
            while True:
                batch = [
                    _row_to_output(r)
                    for r in conn.execute(
                        "SELECT * FROM output_events "
                        "WHERE thread_key = ? AND seq > ? "
                        f"ORDER BY seq ASC LIMIT {_SSE_REPLAY_PAGE_SIZE}",
                        (tk, cursor),
                    ).fetchall()
                ]
                if not batch:
                    break
                raw_evs.extend(batch)
                cursor = batch[-1].seq
                if len(batch) < _SSE_REPLAY_PAGE_SIZE:
                    break
            visible = {e.task_id for e in raw_evs} if after else None
            selected = [
                t
                for t in tasks
                if t.kind in kinds and (visible is None or t.task_id in visible)
            ]
            if turn_limit > 0 and not after and len(selected) > turn_limit:
                selected = selected[-turn_limit:]
            total_turns = len(selected)
            has_more = False
            wire_mode = False
        else:
            kept, total_turns, has_more = select_turn_window(
                tasks, turn_limit=turn_limit, before_turn=before_turn
            )
            need_ids = uncached_window_task_ids(kept)
            raw_evs = ledger._read_events_for_tasks_sync(
                conn,
                tk,
                need_ids,
                include_thread_events=not before_turn,
            )
            selected = list(kept)
            wire_mode = True
        seq_ranges = ClientThreadApi._history_seq_ranges_sync(
            ledger, conn, tk, [t.task_id for t in selected]
        )
        if wire_mode:
            missing = [
                t.task_id for t in selected if t.kind == TaskKind.DISPATCH
            ]
        else:
            seen = {e.task_id for e in raw_evs if e.kind == "task_started"}
            missing = [
                t.task_id
                for t in selected
                if t.kind == TaskKind.DISPATCH and t.task_id not in seen
            ]
        started_map = (
            ledger._read_task_started_map_sync(conn, tk, missing)
            if missing
            else {}
        )
        return {
            "raw_evs": raw_evs,
            "selected": selected,
            "total_turns": total_turns,
            "has_more": has_more,
            "wire_mode": wire_mode,
            "seq_ranges": seq_ranges,
            "started_map": started_map,
            "evs": (
                merge_windowed_events(selected, raw_evs) if wire_mode else None
            ),
        }

    async def _format_turn_window(
        self,
        tk: str,
        tasks: Sequence[TaskRecord],
        win: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, bool]:
        selected = win["selected"]
        evs = (
            win["evs"]
            if win.get("evs") is not None
            else (
                merge_windowed_events(selected, win["raw_evs"])
                if win["wire_mode"]
                else [_event_wire_dict(e) for e in win["raw_evs"]]
            )
        )
        turns = await self._turns_with_started(
            tk,
            selected,
            tasks,
            evs if win["wire_mode"] else win["raw_evs"],
            prefetched_seq_ranges=win["seq_ranges"],
            prefetched_started_map=win["started_map"],
        )
        return evs, turns, win["total_turns"], win["has_more"]

    @staticmethod
    def _read_agents_sync(
        ledger: NikaLedger,
        conn: Any,
        tk: str,
        hidden: frozenset[str],
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM threads WHERE thread_key = ?", (tk,)
        ).fetchone()
        card_agents = ledger._read_card_agents_sync(conn, tk)
        specs = sorted(
            {
                str(t.specialist)
                for t in card_agents
                if str(t.specialist) != "main"
                and not _is_hidden_spec(str(t.specialist), hidden)
            }
        )
        queues = (
            ledger._read_team_queue_sync(
                conn,
                ledger._team_queue_sql(specs),
                specs,
                (*specs, _AGENT_QUEUE_LIMIT),
            )
            if specs
            else {}
        )
        return {
            "t_row": row,
            "thread": _row_to_thread(row) if row is not None else None,
            "card_agents": card_agents,
            "agent_queues": queues,
        }

    @staticmethod
    def _read_panels_sync(
        ledger: NikaLedger,
        conn: Any,
        tk: str,
        hidden: frozenset[str],
    ) -> dict[str, Any]:
        """Read card agents + dispatch board sharing one team_queue query."""
        row = conn.execute(
            "SELECT * FROM threads WHERE thread_key = ?", (tk,)
        ).fetchone()
        thread = _row_to_thread(row) if row is not None else None
        card_agents = ledger._read_card_agents_sync(conn, tk)
        open_tasks = ledger._read_tasks_sync(
            conn, ledger._OPEN_CARD_TASKS_SQL, (tk,)
        )
        specs = sorted(
            {
                str(t.specialist)
                for t in (*card_agents, *open_tasks)
                if t.kind != TaskKind.CONSULT
                and str(t.specialist) != "main"
                and not _is_hidden_spec(str(t.specialist), hidden)
            }
        )
        queues = (
            ledger._read_team_queue_sync(
                conn,
                ledger._team_queue_sql(specs),
                specs,
                (*specs, _AGENT_QUEUE_LIMIT),
            )
            if specs
            else {}
        )
        q_rows = conn.execute(
            "SELECT specialist, COUNT(*) AS n FROM tasks "
            "WHERE thread_key = ? AND status = 'queued' AND kind = 'ingress' "
            "GROUP BY specialist",
            (tk,),
        ).fetchall()
        queue_counts = {str(r["specialist"]): int(r["n"]) for r in q_rows}
        auto_title = _auto_title_sync(conn, thread)
        return {
            "thread": thread,
            "task_rev": read_task_rev_sync(conn, tk),
            "thread_wire": (
                _thread_wire_dict(thread, auto_title)
                if thread is not None
                else None
            ),
            "card_agents": card_agents,
            "queues": queues,
            "open_tasks": open_tasks,
            "queue_counts": queue_counts,
            "execution_mode": (
                str(row["execution_mode"] or "normal")
                if row is not None
                else "normal"
            ),
        }

    async def _panels_payload(
        self,
        tk: str,
        activity_seq: int,
        snap: Mapping[str, Any],
        *,
        packs: Mapping[Any, Any] | None,
        hidden: frozenset[str],
    ) -> dict[str, Any]:
        assert self._deps.ledger is not None
        thread = snap["thread"]
        focus = thread.focus_specialist if thread is not None else "main"
        agents = await _card_agents_payload(
            self._deps.ledger,
            tk=tk,
            focus=focus,
            packs=packs,
            prefetched_card_agents=snap["card_agents"],
            prefetched_queues=snap["queues"],
        )
        board = await build_dispatch_board(
            self._deps.ledger,
            tk,
            hidden_specialists=hidden,
            prefetched_queues=snap["queues"],
            prefetched_open_tasks=snap["open_tasks"],
        )
        return {
            "epoch": self._deps.ledger.get_db_epoch(),
            "db_epoch": self._deps.ledger.get_db_epoch(),
            "thread_epoch": (thread.epoch if thread is not None else "") or "",
            "task_rev": snap["task_rev"],
            "activity_seq": activity_seq,
            "latest_seq": thread.last_output_seq if thread is not None else 0,
            "thread_exists": thread is not None or bool(snap["card_agents"]),
            "agents": agents,
            "focus_specialist": focus,
            "queue_counts": snap["queue_counts"],
            "dispatch_tasks": board["dispatch_tasks"],
            "thread_activity": board["thread_activity"],
        }

    @staticmethod
    def _thread_watermark_sync(conn: Any, tk: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM output_events WHERE thread_key = ?",
            (tk,),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    async def get_panels(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse({"error": "ledger_unavailable"}, status_code=503)
        tk = str(request.path_params["thread_key"])
        sched_deps = getattr(deps.scheduler, "_deps", None)
        packs = getattr(sched_deps, "packs", None)
        hidden = _hidden_specs(packs)
        ledger = deps.ledger
        activity_seq, snap = await ledger.read_snapshot(
            lambda conn, _seq: self._read_panels_sync(ledger, conn, tk, hidden)
        )
        payload = await self._panels_payload(
            tk, activity_seq, snap, packs=packs, hidden=hidden
        )
        return JSONResponse(payload, headers={"Cache-Control": CACHE_NO_CACHE})

    async def get_history_sync(self, request: Request) -> Response:
        """Incremental sync against persistent thread_epoch + seq + task_rev."""
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse({"error": "ledger_unavailable"}, status_code=503)
        ledger = deps.ledger
        tk = str(request.path_params["thread_key"])
        qp = request.query_params
        client_epoch = (qp.get("thread_epoch") or qp.get("epoch") or "").strip()
        raw_since = qp.get("since_seq", qp.get("after_seq", "0")).strip()
        raw_rev = qp.get("since_task_rev", "0").strip()
        try:
            since_seq = int(raw_since) if raw_since else 0
            since_task_rev = int(raw_rev) if raw_rev else 0
        except ValueError:
            return JSONResponse({"error": "invalid_since_seq"}, status_code=400)
        raw_limit = _parse_ascii_uint(qp.get("limit", qp.get("turn_limit", "")))
        turn_limit = min(raw_limit, 200) if raw_limit else HISTORY_TURN_WINDOW

        def _read(conn: Any, _seq: int) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM threads WHERE thread_key = ?", (tk,)
            ).fetchone()
            thread = _row_to_thread(row) if row is not None else None
            latest_seq = self._thread_watermark_sync(conn, tk)
            task_rev = read_task_rev_sync(conn, tk)
            server_epoch = (thread.epoch if thread is not None else "") or ""
            mismatch = (
                thread is None
                or not client_epoch
                or client_epoch != server_epoch
                or since_seq <= 0
                or since_seq > latest_seq
            )
            def _reset_snap() -> dict[str, Any]:
                win = read_projected_window_sync(conn, tk, turn_limit=turn_limit)
                older_turns, older_evs = read_older_open_tasks_sync(
                    conn,
                    tk,
                    win.window_start_ordinal,
                    {str(t["task_id"]) for t in win.turns},
                    win.pending,
                )
                _hydrate_wire_turn_attachments(
                    deps.attachments, conn, tk, [*older_turns, *win.turns]
                )
                act = ledger._read_thread_activity_sync(conn, tk)
                return {
                    "reset": True,
                    "thread": thread,
                    "thread_wire": (
                        _thread_wire_dict(
                            thread, _auto_title_sync(conn, thread), act
                        )
                        if thread is not None
                        else None
                    ),
                    "thread_activity_wire": _board_activity_wire(act),
                    "thread_epoch": server_epoch,
                    "latest_seq": latest_seq,
                    "task_rev": task_rev,
                    "win": win,
                    "older_turns": older_turns,
                    "older_evs": older_evs,
                    "inc": None,
                }

            if mismatch:
                return _reset_snap()
            if since_seq == latest_seq and since_task_rev == task_rev:
                return {
                    "reset": False,
                    "thread": thread,
                    "thread_epoch": server_epoch,
                    "latest_seq": latest_seq,
                    "task_rev": task_rev,
                    "win": None,
                    "inc": None,
                }
            inc = read_incremental_sync(
                conn, tk, since_seq=since_seq, since_task_rev=since_task_rev
            )
            if inc.over_budget:
                return _reset_snap()
            return {
                "reset": False,
                "thread": thread,
                "thread_epoch": server_epoch,
                "latest_seq": latest_seq,
                "task_rev": task_rev,
                "win": None,
                "inc": inc,
            }

        activity_seq, snap = await ledger.read_snapshot(_read)
        thread = snap["thread"]
        common: dict[str, Any] = {
            "epoch": ledger.get_db_epoch(),
            "db_epoch": ledger.get_db_epoch(),
            "thread_epoch": snap["thread_epoch"],
            "task_rev": snap["task_rev"],
            "activity_seq": activity_seq,
            "latest_seq": snap["latest_seq"],
            "last_read_seq": thread.last_read_seq if thread is not None else 0,
        }
        if snap["reset"]:
            win = snap["win"]
            ledger.schedule_projection_persistence(win.pending)
            reset_evs = [*snap["older_evs"], *win.events]
            if snap["older_evs"]:
                reset_evs.sort(key=lambda e: int(e["seq"]))
            return JSONResponse(
                {
                    **common,
                    "epoch_mismatch": True,
                    "reset": True,
                    "unchanged": False,
                    "thread": snap["thread_wire"],
                    "thread_activity": snap["thread_activity_wire"],
                    "turns": [*snap["older_turns"], *win.turns],
                    "events": reset_evs,
                    "total_turns": win.total_turns,
                    "has_more_turns": win.has_more,
                    "oldest_ordinal": win.window_start_ordinal,
                    "next_before_ordinal": win.next_before_ordinal,
                },
                headers={"Cache-Control": CACHE_NO_CACHE},
            )
        inc = snap["inc"]
        if inc is None or (
            not inc.events and not inc.turns and not inc.deleted_task_ids
        ):
            return JSONResponse(
                {
                    **common,
                    "epoch_mismatch": False,
                    "reset": False,
                    "unchanged": True,
                },
                headers={"Cache-Control": CACHE_NO_CACHE},
            )
        ledger.schedule_projection_persistence(inc.pending)
        return JSONResponse(
            {
                **common,
                "epoch_mismatch": False,
                "reset": False,
                "unchanged": False,
                "events": inc.events,
                "turns": inc.turns,
                "replace_events": inc.replace_events,
                "deleted_task_ids": inc.deleted_task_ids,
            },
            headers={"Cache-Control": CACHE_NO_CACHE},
        )


    async def get_history(self, request: Request) -> Response:
        with observe("history.api"):
            return await self._get_history(request)

    async def _get_history(self, request: Request) -> Response:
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
                    "last_read_seq": 0,
                }
            )
        ledger = deps.ledger
        tk = str(request.path_params["thread_key"])
        qp = request.query_params
        params = self._parse_window_params(request)
        (
            turn_limit,
            before_ordinal,
            before_turn,
            compact,
            after,
            include_panels,
        ) = params
        sched_deps = getattr(deps.scheduler, "_deps", None)
        packs = getattr(sched_deps, "packs", None)
        hidden = _hidden_specs(packs)
        if qp.get("agents_only") in ("1", "true"):

            def _read_agents(conn: Any, _seq: int) -> dict[str, Any]:
                return self._read_agents_sync(ledger, conn, tk, hidden)

            activity_seq, snap = await ledger.read_snapshot(_read_agents)
            thread = snap["thread"]
            focus = thread.focus_specialist if thread is not None else "main"
            agents = await _card_agents_payload(
                ledger,
                tk=tk,
                focus=focus,
                packs=packs,
                prefetched_card_agents=snap["card_agents"],
                prefetched_queues=snap["agent_queues"],
            )
            return JSONResponse(
                {
                    "epoch": ledger.get_db_epoch(),
                    "db_epoch": ledger.get_db_epoch(),
                    "thread_epoch": (thread.epoch if thread is not None else "") or "",
                    "activity_seq": activity_seq,
                    "thread_exists": thread is not None or bool(snap["card_agents"]),
                    "agents": agents,
                    "focus_specialist": focus,
                },
                headers={"Cache-Control": CACHE_NO_CACHE},
            )
        thread, task_rev = await asyncio.gather(
            ledger.get_thread(tk),
            ledger._read_fast(lambda conn: read_task_rev_sync(conn, tk)),
        )
        inm = request.headers.get("if-none-match", "")
        headers = self._history_cache_headers(
            request, thread, tk, params, task_rev=task_rev,
            db_epoch=ledger.get_db_epoch(),
        )
        if not include_panels and not (compact and not after):
            etag = headers["ETag"]
            if inm and (inm == "*" or etag in inm):
                return Response(status_code=304, headers=headers)

        if compact and not after:

            def _read_projected(conn: Any, activity_seq: int) -> dict[str, Any]:
                row = conn.execute(
                    "SELECT * FROM threads WHERE thread_key = ?", (tk,)
                ).fetchone()
                snap_thread = _row_to_thread(row) if row is not None else None
                task_rev_snap = read_task_rev_sync(conn, tk)
                snap_headers = self._history_cache_headers(
                    request, snap_thread, tk, params, task_rev=task_rev_snap,
                    db_epoch=ledger.get_db_epoch(),
                )
                snap_etag = snap_headers["ETag"]
                if (
                    not include_panels
                    and inm
                    and (inm == "*" or snap_etag in inm)
                ):
                    return {"not_modified": True, "headers": snap_headers}
                latest_seq = self._thread_watermark_sync(conn, tk)
                win = read_projected_window_sync(
                    conn,
                    tk,
                    turn_limit=turn_limit or HISTORY_TURN_WINDOW,
                    before_ordinal=before_ordinal,
                    before_turn=before_turn,
                )
                older_turns: list[dict[str, Any]] = []
                older_evs: list[dict[str, Any]] = []
                if before_ordinal is None and not before_turn:
                    older_turns, older_evs = read_older_open_tasks_sync(
                        conn,
                        tk,
                        win.window_start_ordinal,
                        {str(t["task_id"]) for t in win.turns},
                        win.pending,
                    )
                _hydrate_wire_turn_attachments(
                    deps.attachments, conn, tk, [*older_turns, *win.turns]
                )
                thread_activity = ledger._read_thread_activity_sync(conn, tk)
                panels_snap = (
                    self._read_panels_sync(ledger, conn, tk, hidden)
                    if include_panels
                    else None
                )
                return {
                    "not_modified": False,
                    "headers": snap_headers,
                    "activity_seq": activity_seq,
                    "latest_seq": latest_seq,
                    "task_rev": task_rev_snap,
                    "thread": snap_thread,
                    "auto_title": _auto_title_sync(conn, snap_thread),
                    "thread_activity": thread_activity,
                    "win": win,
                    "older_turns": older_turns,
                    "older_evs": older_evs,
                    "panels": panels_snap,
                }

            _, bundle = await ledger.read_snapshot(_read_projected)
            headers = bundle["headers"]
            if bundle["not_modified"]:
                return Response(status_code=304, headers=headers)
            win = bundle["win"]
            ledger.schedule_projection_persistence(win.pending)
            snap_thread = bundle["thread"] or thread
            evs = [*bundle["older_evs"], *win.events]
            if bundle["older_evs"]:
                evs.sort(key=lambda e: int(e["seq"]))
            turns = [*bundle["older_turns"], *win.turns]
            focus = (
                snap_thread.focus_specialist if snap_thread is not None else "main"
            )
            payload: dict[str, Any] = {
                "contract_version": 1,
                "epoch": ledger.get_db_epoch(),
                "db_epoch": ledger.get_db_epoch(),
                "thread_epoch": (
                    snap_thread.epoch if snap_thread is not None else ""
                )
                or "",
                "task_rev": bundle["task_rev"],
                "activity_seq": bundle["activity_seq"],
                "thread_exists": snap_thread is not None or bool(turns),
                "thread": (
                    _thread_wire_dict(
                        snap_thread,
                        bundle["auto_title"],
                        bundle["thread_activity"],
                    )
                    if snap_thread is not None
                    else None
                ),
                "events": evs,
                "turns": turns,
                "focus_specialist": focus,
                "latest_seq": bundle["latest_seq"],
                "total_turns": win.total_turns,
                "has_more_turns": win.has_more,
                # Window mode only (compact and no after_seq): ids of the fresh
                # contiguous tail, excluding pinned ancient active turns, so the
                # client anchors its window on the tail instead of the pinned rows.
                "tail_turn_ids": select_tail_turn_ids(
                    turns,
                    turn_limit=turn_limit,
                    before_turn=before_turn,
                ),
                "window_start_ordinal": win.window_start_ordinal,
                "oldest_ordinal": win.window_start_ordinal,
                "next_before_ordinal": win.next_before_ordinal,
                "last_read_seq": (
                    snap_thread.last_read_seq if snap_thread is not None else 0
                ),
                "execution_mode": (
                    snap_thread.execution_mode
                    if snap_thread is not None
                    else "normal"
                ),
                "workspace": (
                    snap_thread.workspace if snap_thread is not None else None
                ),
                "device": (
                    (snap_thread.device or "local")
                    if snap_thread is not None
                    else "local"
                ),
            }
            if include_panels and bundle["panels"] is not None:
                panels_payload = await self._panels_payload(
                    tk,
                    bundle["activity_seq"],
                    bundle["panels"],
                    packs=packs,
                    hidden=hidden,
                )
                payload["thread"] = bundle["panels"]["thread_wire"]
                for key in (
                    "agents",
                    "queue_counts",
                    "dispatch_tasks",
                    "thread_activity",
                ):
                    payload[key] = panels_payload[key]
            else:
                payload["agents"] = []
                payload["queue_counts"] = {}
                payload["dispatch_tasks"] = []
                payload["thread_activity"] = _board_activity_wire(
                    bundle["thread_activity"]
                )
            return JSONResponse(payload, headers=headers)

        def _read_raw(conn: Any, activity_seq: int) -> dict[str, Any]:
            tasks = ledger._read_tasks_sync(
                conn,
                "SELECT * FROM tasks WHERE thread_key = ? "
                "ORDER BY created_at ASC",
                (tk,),
            )
            panels_snap = (
                self._read_panels_sync(ledger, conn, tk, hidden)
                if include_panels
                else None
            )
            return {
                "activity_seq": activity_seq,
                "task_rev": read_task_rev_sync(conn, tk),
                "tasks": tasks,
                "panels": panels_snap,
                "win": self._read_turn_window_sync(
                    ledger,
                    conn,
                    tk,
                    tasks,
                    after=after,
                    compact=compact,
                    turn_limit=turn_limit,
                    before_turn=before_turn,
                ),
            }

        _, raw_snap = await ledger.read_snapshot(_read_raw)
        snap_thread = thread
        tasks = raw_snap["tasks"]
        evs, turns, total_turns, has_more = await self._format_turn_window(
            tk, tasks, raw_snap["win"]

        )
        focus = snap_thread.focus_specialist if snap_thread is not None else "main"
        raw_payload: dict[str, Any] = {
            "epoch": ledger.get_db_epoch(),
            "db_epoch": ledger.get_db_epoch(),
            "thread_epoch": (
                snap_thread.epoch if snap_thread is not None else ""
            )
            or "",
            "task_rev": raw_snap["task_rev"],
            "activity_seq": raw_snap["activity_seq"],
            "thread_exists": snap_thread is not None,
            "events": evs,
            "turns": turns,
            "focus_specialist": focus,
            "latest_seq": (
                snap_thread.last_output_seq if snap_thread is not None else 0
            ),
            "total_turns": total_turns,
            "has_more_turns": has_more,
            "last_read_seq": (
                snap_thread.last_read_seq if snap_thread is not None else 0
            ),
            "execution_mode": (
                snap_thread.execution_mode if snap_thread is not None else "normal"
            ),
            "agents": [],
            "queue_counts": {},
            "dispatch_tasks": [],
            "thread_activity": None,
        }
        if include_panels and raw_snap["panels"] is not None:
            panels_payload = await self._panels_payload(
                tk,
                raw_snap["activity_seq"],
                raw_snap["panels"],
                packs=packs,
                hidden=hidden,
            )
            for key in (
                "agents",
                "queue_counts",
                "dispatch_tasks",
                "thread_activity",
            ):
                raw_payload[key] = panels_payload[key]
        return JSONResponse(raw_payload, headers=headers)

    async def _dispatch_detail(self, task: TaskRecord) -> dict[str, Any]:
        mode = "async" if task.async_wait else "sync"
        if self._deps.ledger is not None:
            started = await self._deps.ledger.get_task_started_map(
                task.thread_key, [task.task_id]
            )
            payload = started.get(task.task_id)
            if payload is not None:
                full = payload.get("dispatch_full")
                if isinstance(full, Mapping):
                    return dict(full)
        return recover_dispatch_brief(
            (),
            origin_call_id=task.origin_call_id or "",
            fallback_prompt=task.prompt,
            mode=mode,
        )

    async def get_task_detail(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        tk = str(request.path_params["thread_key"])
        task_id = str(request.path_params["task_id"])
        task = await deps.ledger.get_task(task_id)
        if task is None or task.thread_key != tk:
            return JSONResponse({"error": "task_not_found"}, status_code=404)
        raw_summary = str(task.summary or "")
        if len(task.prompt) > 8 * 1024:
            prompt = await asyncio.to_thread(redact_display_text, task.prompt)
        else:
            prompt = redact_display_text(task.prompt)
        prompt_clipped = False
        if len(raw_summary) > 8 * 1024:
            summary, _, _ = await asyncio.to_thread(
                _clip, raw_summary, 32 * 1024
            )
        else:
            summary, _, _ = _clip(raw_summary, 32 * 1024)
        payload: dict[str, Any] = {
            "ok": True,
            "task_id": task.task_id,
            "thread_key": tk,
            "session_id": task.session_id,
            "kind": task.kind.value,
            "specialist": str(task.specialist),
            "status": task.status.value,
            "report_status": (
                task.report_status.value if task.report_status else ""
            ),
            "parent_task_id": task.parent_task_id or "",
            "origin_event_id": task.origin_event_id or "",
            "origin_call_id": task.origin_call_id or "",
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "prompt": prompt,
            "prompt_truncated": prompt_clipped,
            "summary": summary,
        }
        if task.kind == TaskKind.DISPATCH:
            payload["dispatch"] = await self._dispatch_detail(task)
            if task.status == TaskStatus.QUEUED:
                board = await build_dispatch_board(deps.ledger, tk)
                for item in board["dispatch_tasks"]:
                    if item["task_id"] == task_id:
                        payload["queue_position"] = item["queue_position"]
                        payload["ahead_count"] = item["ahead_count"]
                        payload["busy_elsewhere"] = item["busy_elsewhere"]
                        payload["running_preview"] = item["running_preview"]
                        break
        return JSONResponse(payload)

    async def get_dispatch_board(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        tk = str(request.path_params["thread_key"])
        sched_deps = getattr(deps.scheduler, "_deps", None)
        packs = getattr(sched_deps, "packs", None)
        hidden = frozenset(
            str(k) for k in (packs or {}) if is_hidden_specialist(packs, str(k))
        )
        board = await build_dispatch_board(
            deps.ledger, tk, hidden_specialists=hidden
        )
        return JSONResponse({"ok": True, "thread_key": tk, **board})

    async def post_message(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.scheduler is None:
            return JSONResponse(
                {"error": "scheduler_unavailable"}, status_code=503
            )
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        return await _dispatch_web_message(
            deps,
            str(request.path_params["thread_key"]),
            payload,
            devices=self._devices,
        )

    async def post_btw(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.scheduler is None:
            return JSONResponse(
                {"error": "scheduler_unavailable"}, status_code=503
            )
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        tk = str(request.path_params["thread_key"])
        text = _str_field(payload, "text")
        if not text:
            return JSONResponse(
                {"error": "empty_btw_question"}, status_code=400
            )
        try:
            handle = await deps.scheduler.start_btw(
                thread_key=tk, question=text
            )
        except BtwBusyError:
            return JSONResponse(
                {"error": "btw_concurrency_limit"}, status_code=429
            )
        except BtwClosedError:
            return JSONResponse({"error": "scheduler_closed"}, status_code=503)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return StreamingResponse(
            _btw_sse_stream(request, handle),
            media_type="text/event-stream",
            headers={
                "Cache-Control": CACHE_NO_CACHE,
                "X-Accel-Buffering": "no",
            },
        )

    async def put_thread_title(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        tk = str(request.path_params["thread_key"]).strip()
        if not tk:
            return JSONResponse(
                {"ok": False, "error": "invalid_thread_key"}, status_code=400
            )
        raw_title = payload.get("title", "")
        if not isinstance(raw_title, str):
            return JSONResponse({"error": "invalid_title"}, status_code=400)
        try:
            await deps.ledger.set_thread_title(tk, raw_title)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        thread = await deps.ledger.get_thread(tk)
        assert thread is not None
        auto_map = await deps.ledger.first_prompts_for_threads([tk])
        title = display_thread_title(thread, auto_map.get(tk, "")) or tk
        if deps.event_bus is not None:
            await deps.event_bus.emit(
                thread_key=tk,
                task_id="",
                session_id="",
                specialist="",
                kind="title_updated",
                payload={"title": title, "custom_title": thread.custom_title},
            )
        return JSONResponse(
            {
                "ok": True,
                "thread_key": tk,
                "title": title,
                "custom_title": thread.custom_title,
            }
        )

    async def _read_json_payload(
        self, request: Request
    ) -> tuple[dict[str, Any] | None, Response | None]:
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return None, JSONResponse(
                {"error": "payload_too_large"}, status_code=413
            )
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return None, JSONResponse(
                {"error": ERR_INVALID_JSON}, status_code=400
            )
        return payload, None

    async def create_group(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        payload, err = await self._read_json_payload(request)
        if err is not None:
            return err
        assert payload is not None
        raw_name = payload.get("name")
        if not isinstance(raw_name, str):
            return JSONResponse(
                {"ok": False, "error": "invalid_group_name"}, status_code=400
            )
        try:
            group = await deps.ledger.create_thread_group(raw_name)
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "invalid_group_name"}, status_code=400
            )
        return JSONResponse({"ok": True, "group": _group_wire_dict(group)})

    async def update_group(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        payload, err = await self._read_json_payload(request)
        if err is not None:
            return err
        assert payload is not None
        gid = str(request.path_params["group_id"])
        raw_name = payload.get("name")
        raw_collapsed = payload.get("collapsed")
        if raw_name is not None and not isinstance(raw_name, str):
            return JSONResponse(
                {"ok": False, "error": "invalid_group_name"}, status_code=400
            )
        if raw_collapsed is not None and not isinstance(raw_collapsed, bool):
            return JSONResponse(
                {"ok": False, "error": "invalid_collapsed"}, status_code=400
            )
        try:
            group = await deps.ledger.update_thread_group(
                gid, name=raw_name, collapsed=raw_collapsed
            )
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "invalid_group_name"}, status_code=400
            )
        if group is None:
            return JSONResponse(
                {"ok": False, "error": "group_not_found"}, status_code=404
            )
        return JSONResponse({"ok": True, "group": _group_wire_dict(group)})

    async def sort_group(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        payload, err = await self._read_json_payload(request)
        if err is not None:
            return err
        assert payload is not None
        by = payload.get("by", "activity")
        if by != "activity":
            return JSONResponse(
                {"ok": False, "error": "invalid_sort_by"}, status_code=400
            )
        gid = str(request.path_params["group_id"])
        found = await deps.ledger.sort_thread_group_by_activity(gid)
        if not found:
            return JSONResponse(
                {"ok": False, "error": "group_not_found"}, status_code=404
            )
        return JSONResponse({"ok": True})

    async def delete_group(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        gid = str(request.path_params["group_id"])
        deleted = await deps.ledger.delete_thread_group(gid)
        if not deleted:
            return JSONResponse(
                {"ok": False, "error": "group_not_found"}, status_code=404
            )
        return JSONResponse({"ok": True})

    async def put_thread_group(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        payload, err = await self._read_json_payload(request)
        if err is not None:
            return err
        assert payload is not None
        tk = str(request.path_params["thread_key"])
        raw_gid = payload.get("group_id")
        if raw_gid is not None and not isinstance(raw_gid, str):
            return JSONResponse(
                {"ok": False, "error": "invalid_group_id"}, status_code=400
            )
        gid = raw_gid or None
        raw_target = payload.get("target_thread_key")
        if raw_target is not None and not isinstance(raw_target, str):
            return JSONResponse(
                {"ok": False, "error": "invalid_target_thread"},
                status_code=400,
            )
        raw_pos = payload.get("position", "before")
        if not isinstance(raw_pos, str):
            return JSONResponse(
                {"ok": False, "error": "invalid_position"}, status_code=400
            )
        try:
            updated = await deps.ledger.set_thread_group(
                tk,
                gid,
                target_thread_key=raw_target or None,
                position=raw_pos,
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        if not updated:
            return JSONResponse(
                {"ok": False, "error": "thread_not_found"}, status_code=404
            )
        return JSONResponse({"ok": True, "thread_key": tk, "group_id": gid})

    async def post_fork(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"ok": False, "error": "ledger_unavailable"}, status_code=503
            )
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"ok": False, "error": "payload_too_large"}, status_code=413
            )
        if raw_body.strip():
            payload, ok = _parse_json_object(raw_body)
            if not ok:
                return JSONResponse(
                    {"ok": False, "error": ERR_INVALID_JSON}, status_code=400
                )
        else:
            payload = {}
        fields = ("anchor_task_id", "title", "idempotency_key")
        if any(
            key in payload and not isinstance(payload[key], str)
            for key in fields
        ):
            return JSONResponse(
                {"ok": False, "error": "invalid_fork_request"}, status_code=400
            )
        store = (
            deps.scheduler._deps.store if deps.scheduler is not None else None
        )
        attachments = (
            deps.attachments
            if isinstance(deps.attachments, AttachmentStore)
            else None
        )
        tk = str(request.path_params["thread_key"])
        try:
            result = await fork_thread(
                deps.ledger,
                store,
                attachments,
                thread_key=tk,
                anchor_task_id=str(payload.get("anchor_task_id", "")),
                title=str(payload.get("title", "")),
                idempotency_key=str(payload.get("idempotency_key", "")),
            )
        except ForkNotFoundError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=404
            )
        except ForkBusyError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=409
            )
        except ForkBoundaryError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422
            )
        except ForkValidationError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        if deps.event_bus is not None and not result.reused:
            await deps.event_bus.emit(
                thread_key=result.thread_key,
                task_id="",
                session_id="",
                specialist="",
                kind="title_updated",
                payload={
                    "title": result.title,
                    "custom_title": result.custom_title,
                },
            )
        return JSONResponse(
            {
                "ok": True,
                "thread_key": result.thread_key,
                "title": result.title,
                "custom_title": result.custom_title,
                "anchor_task_id": result.anchor_task_id,
                "forked_from_thread_key": tk,
                "group_id": result.group_id,
                "reused": result.reused,
            }
        )

    async def get_checkpoints(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"ok": False, "error": "ledger_unavailable"}, status_code=503
            )
        from nika.runtime.rewind_command import list_checkpoints
        from nika.runtime.rewind_restore import list_rewind_backups

        raw_limit = str(request.query_params.get("limit", "20")).strip()
        limit = int(raw_limit) if raw_limit.isdigit() else 20
        tk = str(request.path_params["thread_key"])
        anchors = await list_checkpoints(deps.ledger, tk, limit=limit)
        backups = await list_rewind_backups(deps.ledger, tk, limit=limit)
        return JSONResponse(
            {
                "ok": True,
                "thread_key": tk,
                "backups": [
                    {
                        "backup_id": b.backup_id,
                        "anchor_task_id": b.anchor_task_id,
                        "mode": b.mode,
                        "created_at": b.created_at,
                    }
                    for b in backups
                ],
                "checkpoints": [
                    {
                        "task_id": a.task_id,
                        "created_at": a.created_at,
                        "prompt": a.prompt,
                        "file_count": a.file_count,
                        "kind": a.kind,
                    }
                    for a in anchors
                ],
            }
        )

    async def post_rewind(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"ok": False, "error": "ledger_unavailable"}, status_code=503
            )
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"ok": False, "error": "payload_too_large"}, status_code=413
            )
        payload, ok = (
            _parse_json_object(raw_body) if raw_body.strip() else ({}, True)
        )
        if not ok:
            return JSONResponse(
                {"ok": False, "error": "invalid_rewind_request"},
                status_code=400,
            )
        from nika.runtime.rewind_ops import (
            RewindBoundaryError,
            RewindBusyError,
            RewindNotFoundError,
            RewindValidationError,
            restore_backup,
            rewind,
        )
        from nika.runtime.rewind_restore import RewindBackupError

        store = (
            deps.scheduler._deps.store if deps.scheduler is not None else None
        )
        tk = str(request.path_params["thread_key"])
        try:
            backup_id = _str_field(payload, "backup_id")
            if backup_id or payload.get("undo") is True:
                result = await restore_backup(
                    deps.ledger,
                    store,
                    thread_key=tk,
                    backup_id=backup_id,
                    scheduler=deps.scheduler,
                )
            else:
                result = await rewind(
                    deps.ledger,
                    store,
                    thread_key=tk,
                    anchor_task_id=_str_field(payload, "anchor_task_id"),
                    mode=_str_field(payload, "mode") or "both",
                    scheduler=deps.scheduler,
                )
        except RewindValidationError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        except RewindNotFoundError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=404
            )
        except RewindBusyError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=409
            )
        except RewindBoundaryError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422
            )
        except RewindBackupError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422
            )
        return JSONResponse(
            {
                "ok": True,
                "thread_key": result.thread_key,
                "anchor_task_id": result.anchor_task_id,
                "mode": result.mode,
                "restored": list(result.restored),
                "conflicts": list(result.conflicts),
                "removed_tasks": result.removed_tasks,
                "backup_id": result.backup_id,
            }
        )

    async def post_regenerate(self, request: Request) -> Response:
        from nika.core.attachments import format_attachments_block

        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None or deps.scheduler is None:
            return JSONResponse(
                {"ok": False, "error": "scheduler_unavailable"},
                status_code=503,
            )
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"ok": False, "error": "payload_too_large"}, status_code=413
            )
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse(
                {"ok": False, "error": ERR_INVALID_JSON}, status_code=400
            )
        for field in ("task_id", "model", "idempotency_key"):
            if field in payload and not isinstance(payload[field], str):
                return JSONResponse(
                    {"ok": False, "error": "invalid_regenerate_request"},
                    status_code=400,
                )
        task_id = _str_field(payload, "task_id").strip()
        model = _str_field(payload, "model").strip()
        key = _str_field(payload, "idempotency_key").strip()
        if not task_id or not key or len(key) > _MAX_IDEMPOTENCY_KEY_CHARS:
            return JSONResponse(
                {"ok": False, "error": "invalid_regenerate_request"},
                status_code=400,
            )
        tk = str(request.path_params["thread_key"])
        task = await deps.ledger.get_task(task_id)
        if task is None or task.thread_key != tk:
            return JSONResponse(
                {"ok": False, "error": "task_not_found"}, status_code=404
            )
        if task.kind != TaskKind.INGRESS or task.parent_task_id is not None:
            return JSONResponse(
                {"ok": False, "error": "anchor_must_be_top_level_turn"},
                status_code=422,
            )
        if task.status not in (
            TaskStatus.DONE,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        ):
            return JSONResponse(
                {"ok": False, "error": "task_not_settled"}, status_code=409
            )
        if model:
            router = _resolve_model_router(deps)
            backends = getattr(router, "_backends", None)
            if not isinstance(backends, Mapping) or model not in backends:
                return JSONResponse(
                    {"ok": False, "error": "unknown_model"}, status_code=400
                )

        # Bind the deterministic ingress event to (key, model) so replaying
        # the same idempotency key with another model fails closed.
        model_tag = hashlib.sha256(model.encode("utf-8")).hexdigest()[:16]
        regen_event_id = f"web:regen:{key}:{model_tag}"
        store = deps.scheduler._deps.store
        attachments = (
            deps.attachments
            if isinstance(deps.attachments, AttachmentStore)
            else None
        )
        async with self._regen_lock(key):
            try:
                await check_regenerate_binding(
                    deps.ledger,
                    store,
                    idempotency_key=key,
                    thread_key=tk,
                    anchor_task_id=task_id,
                    event_id=regen_event_id,
                )
                fork_res = await fork_thread(
                    deps.ledger,
                    store,
                    attachments,
                    thread_key=tk,
                    anchor_task_id=task_id,
                    idempotency_key=key,
                    exclude_anchor=True,
                )
            except ForkNotFoundError as exc:
                return JSONResponse(
                    {"ok": False, "error": str(exc)}, status_code=404
                )
            except ForkBusyError as exc:
                return JSONResponse(
                    {"ok": False, "error": str(exc)}, status_code=409
                )
            except ForkBoundaryError as exc:
                return JSONResponse(
                    {"ok": False, "error": str(exc)}, status_code=422
                )
            except ForkValidationError as exc:
                return JSONResponse(
                    {"ok": False, "error": str(exc)}, status_code=400
                )

            replay_prompt = task.prompt
            cloned_refs = []
            base_text, raw_att_block = _split_trailing_attachments(task.prompt)
            att_ids = list(dict.fromkeys(_ATT_ID_RE.findall(raw_att_block)))
            if att_ids:
                refs = []
                for aid in att_ids:
                    ref = (
                        await asyncio.to_thread(attachments.get_ref, aid)
                        if attachments is not None
                        else None
                    )
                    if ref is not None:
                        refs.append(ref)
                path_map: dict[str, str] = {}
                if refs and attachments is not None:
                    try:
                        path_map = await asyncio.to_thread(
                            attachments.clone_refs_for_session,
                            refs,
                            fork_res.thread_key,
                        )
                    except OSError as exc:
                        logger.warning(
                            "Regenerate attachment clone failed: %s", exc
                        )
                cloned_refs = [
                    replace(ref, local_path=path_map[ref.local_path])
                    for ref in refs
                    if ref.local_path in path_map
                ]
                cloned_ids = {ref.attachment_id for ref in cloned_refs}
                att_block = format_attachments_block(cloned_refs)
                for aid in att_ids:
                    if aid not in cloned_ids:
                        att_block = att_block or "[Attachments]"
                        att_block += f"\n- expired:{aid} (原附件已过期)"
                if att_block:
                    replay_prompt = (
                        "\n\n".join(p for p in (base_text, att_block) if p)
                        or "[附件]"
                    )

            outcome = await deps.scheduler.ingest_with_outcome(
                IngressEnvelope(
                    event_id=regen_event_id,
                    source=IngressSource.WEB,
                    thread_key=fork_res.thread_key,
                    prompt=replay_prompt,
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    actor_id="web_owner",
                    speaker=SpeakerContext(actor_id="web_owner", is_owner=True),
                    attachments=tuple(cloned_refs),
                    requested_specialist=str(task.specialist),
                    requested_model=model or None,
                    send_mode="auto",
                )
            )
        if deps.event_bus is not None and not fork_res.reused:
            await deps.event_bus.emit(
                thread_key=fork_res.thread_key,
                task_id="",
                session_id="",
                specialist="",
                kind="title_updated",
                payload={
                    "title": fork_res.title,
                    "custom_title": fork_res.custom_title,
                },
            )
        return JSONResponse(
            {
                "ok": True,
                "thread_key": fork_res.thread_key,
                "task_id": outcome.task_id,
                "title": fork_res.title,
                "custom_title": fork_res.custom_title,
                "anchor_task_id": task_id,
                "forked_from_thread_key": tk,
                "model": model,
                "group_id": fork_res.group_id,
                "reused": fork_res.reused,
                "duplicate": outcome.duplicate,
            }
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
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        try:
            kind = ControlActionKind(_str_field(payload, "action").lower())
        except ValueError:
            return JSONResponse({"error": "invalid_action"}, status_code=400)
        target = _str_field(payload, "target")
        if kind == ControlActionKind.STOP_TASK:
            target = target or _str_field(payload, "task_id")
            if not target:
                return JSONResponse(
                    {"ok": False, "error": "missing_task_id"}, status_code=400
                )
        res = await deps.scheduler.apply_control(
            ControlAction(
                action=kind,
                thread_key=str(request.path_params["thread_key"]),
                source="web",
                actor_id="web_owner",
                event_id=_str_field(payload, "event_id"),
                idempotency_key=(
                    _str_field(payload, "idempotency_key")
                    or _str_field(payload, "client_request_id")
                ),
                text=_str_field(payload, "text"),
                approval_id=_str_field(payload, "approval_id"),
                decision=_str_field(payload, "decision"),
                target=target,
                specialist=_str_field(payload, "specialist"),
            )
        )
        if kind == ControlActionKind.STOP_TASK and res.get("error") == "task_not_found":
            return JSONResponse(res, status_code=404)
        return JSONResponse(res)

    async def get_thread_queue(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        tk = str(request.path_params["thread_key"])
        spec = request.query_params.get("specialist", "").strip()
        if not spec:
            spec = (await deps.ledger.get_focus_specialist(tk)) or "main"
        rows = await deps.ledger.list_thread_queue(tk, spec)
        running = await deps.ledger.get_running_specialist_task(tk, spec)
        parallel_elsewhere = False
        if spec not in ("main", WISH_SPECIALIST):
            inflight = await deps.ledger.list_specialist_queue(spec, limit=8)
            parallel_elsewhere = any(
                t.thread_key != tk
                and t.status == TaskStatus.RUNNING
                and (running is None or t.task_id != running.task_id)
                for t in inflight
            )
        return JSONResponse(
            {
                "ok": True,
                "specialist": spec,
                "running_task_id": running.task_id if running else "",
                "specialist_busy": running is not None,
                "parallel_elsewhere": parallel_elsewhere,
                # Authenticated single-user owner view: return the exact raw
                # prompt so queue_edit never overwrites secrets with "***".
                "items": [
                    {
                        "task_id": t.task_id,
                        "prompt": t.prompt,
                        "created_at": t.created_at,
                        "position": idx,
                    }
                    for idx, t in enumerate(rows, start=1)
                ],
            }
        )

    async def _focused_role(self, tk: str, explicit: str = "") -> str:
        if explicit.strip():
            return explicit.strip()
        if self._deps.ledger is not None:
            focus = await self._deps.ledger.get_focus_specialist(tk)
            if focus:
                return focus
        return "main"

    async def get_model(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        router = _resolve_model_router(deps)
        if router is None:
            return JSONResponse(
                {"error": "model_routing_unavailable"}, status_code=503
            )
        tk = str(request.path_params["thread_key"])
        role = await self._focused_role(
            tk, request.query_params.get("specialist", "")
        )
        target = router.for_specialist(role, "fast")
        return JSONResponse(target.describe_models())

    async def get_context(self, request: Request) -> Response:
        from nika.runtime.scheduler import _lookup_pack

        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None or deps.scheduler is None:
            return JSONResponse(
                {"error": "scheduler_unavailable"}, status_code=503
            )
        tk = str(request.path_params["thread_key"])
        role = await self._focused_role(
            tk, request.query_params.get("specialist", "")
        )
        pack = _lookup_pack(deps.scheduler._deps.packs, role)
        window = (
            pack.loop_config.context_window
            if pack is not None
            else DEFAULT_METER_WINDOW
        )
        reserve = (
            pack.loop_config.output_reserve
            if pack is not None
            else DEFAULT_METER_RESERVE
        )
        model_alias: str | None = None
        router = _resolve_model_router(deps)
        if router is not None:
            try:
                info = router.for_specialist(role, "fast").describe_models()
            except Exception:  # noqa: BLE001
                info = {}
            if isinstance(info, Mapping):
                raw_model = info.get("model")
                if isinstance(raw_model, str) and raw_model:
                    model_alias = raw_model
                raw_window = info.get("context_window")
                if (
                    isinstance(raw_window, int)
                    and not isinstance(raw_window, bool)
                    and raw_window > 0
                ):
                    window = raw_window
        reserve = min(reserve, max(0, window // 4))
        agent_task = await deps.ledger.get_latest_card_agent(tk, role)
        if agent_task is None or not agent_task.session_id:
            snap = empty_snapshot(
                specialist=role,
                context_window=window,
                output_reserve=reserve,
                model=model_alias,
            )
            return JSONResponse(snap, headers={"Cache-Control": CACHE_NO_CACHE})
        sid = agent_task.session_id
        thread = await deps.ledger.get_thread(tk)
        busy = bool(thread and thread.active_task_id) or (
            sid in deps.scheduler._bridges
        )
        if not busy:
            busy = await deps.ledger.get_active_session_task(sid) is not None
        archived = bool(thread and thread.archived_at)
        snap = await CONTEXT_METERS.snapshot_for(
            deps.scheduler._deps.store,
            sid,
            specialist=role,
            context_window=window,
            output_reserve=reserve,
            can_compact=not busy and not archived,
            model=model_alias,
        )
        return JSONResponse(snap, headers={"Cache-Control": CACHE_NO_CACHE})

    async def post_model(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        router = _resolve_model_router(deps)
        if router is None:
            return JSONResponse(
                {"error": "model_routing_unavailable"}, status_code=503
            )
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        tk = str(request.path_params["thread_key"])
        role = await self._focused_role(tk, _str_field(payload, "specialist"))
        alias = _str_field(payload, "model")
        try:
            info = router.for_specialist(role, "fast").switch_model(alias)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, **info})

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
        req_thread_epoch = str(
            request.query_params.get("thread_epoch", "")
        ).strip()
        if req_thread_epoch and deps.ledger is not None:
            thread = await deps.ledger.get_thread(tk)
            cur_epoch = str(thread.epoch or "") if thread is not None else ""
            if cur_epoch and cur_epoch != req_thread_epoch:
                return JSONResponse(
                    {"epoch_mismatch": True, "thread_epoch": cur_epoch},
                    status_code=409,
                )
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

    async def post_thread_read(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.ledger is None:
            return JSONResponse(
                {"error": "scheduler_unavailable"}, status_code=503
            )
        tk = str(request.path_params["thread_key"])
        thread = await deps.ledger.get_thread(tk)
        if thread is None:
            return JSONResponse({"error": "thread_not_found"}, status_code=404)
        raw_body, within_limit = await _read_bounded_body(request, 4096)
        if not within_limit:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(raw_body)
        raw_seq = payload.get("seq") if ok else None
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int):
            return JSONResponse({"error": "invalid_seq"}, status_code=400)
        if raw_seq < 0:
            return JSONResponse({"error": "invalid_seq"}, status_code=400)
        read_seq = await deps.ledger.mark_thread_read(tk, raw_seq)
        return JSONResponse(
            {"ok": True, "thread_key": tk, "last_read_seq": read_seq}
        )

    async def stream_global_events(self, request: Request) -> Response:
        deps = self._deps
        deny = _require_web_auth(deps, request)
        if deny is not None:
            return deny
        if deps.event_bus is None or deps.ledger is None:
            return JSONResponse(
                {"error": "event_bus_not_configured"}, status_code=503
            )
        after = _parse_after_seq(request)
        raw_lim = request.query_params.get("limit", "")
        lim = _parse_ascii_uint(raw_lim) or 0
        return StreamingResponse(
            _global_sse_event_stream(
                deps.event_bus,
                deps.ledger,
                request,
                after_seq=after,
                max_events=lim,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": CACHE_NO_CACHE,
                "X-Accel-Buffering": "no",
            },
        )

    def routes(self) -> list[Route]:
        return [
            Route("/api/events", self.stream_global_events, methods=["GET"]),
            Route("/api/search", self.get_search, methods=["GET"]),
            Route("/api/threads", self.list_threads, methods=["GET"]),
            Route(
                "/api/threads/{thread_key:path}/history/sync",
                self.get_history_sync,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/history",
                self.get_history,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/panels",
                self.get_panels,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/queue",
                self.get_thread_queue,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/messages",
                self.post_message,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/btw",
                self.post_btw,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/fork",
                self.post_fork,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/regenerate",
                self.post_regenerate,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/checkpoints",
                self.get_checkpoints,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/rewind",
                self.post_rewind,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/tasks/{task_id}",
                self.get_task_detail,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/control",
                self.post_control,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/title",
                self.put_thread_title,
                methods=["PUT"],
            ),
            Route(
                "/api/threads/{thread_key:path}/read",
                self.post_thread_read,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/group",
                self.put_thread_group,
                methods=["PUT"],
            ),
            Route("/api/groups", self.create_group, methods=["POST"]),
            Route(
                "/api/groups/{group_id}",
                self.update_group,
                methods=["PATCH"],
            ),
            Route(
                "/api/groups/{group_id}",
                self.delete_group,
                methods=["DELETE"],
            ),
            Route(
                "/api/groups/{group_id}/sort",
                self.sort_group,
                methods=["POST"],
            ),
            Route(
                "/api/threads/{thread_key:path}/events",
                self.stream_events,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/context",
                self.get_context,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/dispatch-board",
                self.get_dispatch_board,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/model",
                self.get_model,
                methods=["GET"],
            ),
            Route(
                "/api/threads/{thread_key:path}/model",
                self.post_model,
                methods=["POST"],
            ),
        ]
