"""Structured dispatch brief previews and exact parent tool-call recovery."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from nextloop import EventType

from nika.contracts import (
    TASK_EXECUTABLE_STATUSES,
    PeerMessageRequest,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.wish_mode import WISH_SPECIALIST
from nika.error_view import redact_display_text

_GOAL_PREVIEW_CHARS = 800
_SECTION_PREVIEW_CHARS = 600
_FILES_PREVIEW_COUNT = 12
_FILE_PREVIEW_CHARS = 240
_FULL_GOAL_CHARS = 64 * 1024
_FULL_SECTION_CHARS = 32 * 1024
_BOARD_QUEUE_LIMIT = 50
_AGENT_QUEUE_LIMIT = 200
_BOARD_TITLE_CHARS = 120


_SEAM_TAIL_RE = re.compile(r"[A-Za-z0-9_+/=:.-]{3,512}$")
_DANGLING_KV_RE = re.compile(
    r"(?i)(?:^|(?<=[\s;]))(?:export\s+)?"
    r"[A-Za-z_][A-Za-z0-9_]{0,127}[:=]\s*[\"']?[A-Za-z0-9_+/=-]{0,512}$"
)
_PRE_REDACT_MARGIN = 4096


def _clip_preview(text: str, limit: int) -> tuple[str, bool]:
    """Bound regex work to a small seam-safe window, redact, then slice."""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return redact_display_text(cleaned), False
    window = cleaned[: limit + _PRE_REDACT_MARGIN]
    seam = _DANGLING_KV_RE.sub("", window[-640:])
    window = window[:-640] + seam if len(window) > 640 else seam
    redacted = redact_display_text(window)
    if len(redacted) <= limit:
        return redacted.rstrip() + "…", True
    head = redacted[:limit]
    trimmed = _SEAM_TAIL_RE.sub("", head[-512:])
    head = (head[:-512] + trimmed if len(head) > 512 else trimmed).rstrip()
    return head + "…", True


def parse_dispatch_prompt(prompt: str) -> dict[str, Any]:
    """Parse render_prompt() sections strictly from the tail in render order.

    Headers like [Files] or [Acceptance] appearing inside the user's goal or
    constraints are left intact instead of being split by rfind.
    """
    rest = prompt.strip()
    files: list[str] = []
    constraints = ""
    acceptance = ""
    acc_mark = "\n\n[Acceptance]\n"
    idx = rest.rfind(acc_mark)
    if idx >= 0:
        acceptance = rest[idx + len(acc_mark) :].strip()
        rest = rest[:idx].rstrip()
    cons_mark = "\n\n[Constraints]\n"
    idx = rest.rfind(cons_mark)
    if idx >= 0:
        constraints = rest[idx + len(cons_mark) :].strip()
        rest = rest[:idx].rstrip()
    files_mark = "\n\n[Files]\n"
    idx = rest.rfind(files_mark)
    if idx >= 0:
        body = rest[idx + len(files_mark) :].strip()
        lines = body.splitlines()
        if lines and all(ln.startswith("- ") for ln in lines):
            files = [ln[2:].strip() for ln in lines]
            rest = rest[:idx].rstrip()
    return {
        "goal": rest,
        "files": files,
        "constraints": constraints,
        "acceptance": acceptance,
    }


def _mode_for_request(req: PeerMessageRequest, explicit: str) -> str:
    if explicit:
        return explicit
    return "sync" if req.wait else "async"


def dispatch_preview(
    source: PeerMessageRequest | str,
    *,
    mode: str = "",
    truncated: bool = False,
) -> dict[str, Any]:
    """Return a bounded, redacted structured dispatch brief for list views."""
    fields: dict[str, Any]
    if isinstance(source, PeerMessageRequest):
        fields = {
            "goal": source.message,
            "files": list(source.files),
            "constraints": source.constraints,
            "acceptance": source.acceptance,
        }
        resolved_mode = _mode_for_request(source, mode)
    else:
        fields = parse_dispatch_prompt(str(source))
        resolved_mode = mode
    goal, g_trunc = _clip_preview(fields["goal"], _GOAL_PREVIEW_CHARS)
    cons, c_trunc = _clip_preview(
        fields["constraints"], _SECTION_PREVIEW_CHARS
    )
    acc, a_trunc = _clip_preview(
        fields["acceptance"], _SECTION_PREVIEW_CHARS
    )
    raw_files = [str(f) for f in fields["files"]]
    files_out: list[str] = []
    f_trunc = len(raw_files) > _FILES_PREVIEW_COUNT
    for item in raw_files[:_FILES_PREVIEW_COUNT]:
        clipped, one_trunc = _clip_preview(item, _FILE_PREVIEW_CHARS)
        files_out.append(clipped)
        f_trunc = f_trunc or one_trunc
    return {
        "goal": goal,
        "files": files_out,
        "constraints": cons,
        "acceptance": acc,
        "mode": resolved_mode,
        "truncated": bool(
            truncated or g_trunc or c_trunc or a_trunc or f_trunc
        ),
    }


def dispatch_brief_from_request(
    req: PeerMessageRequest, *, mode: str = ""
) -> dict[str, Any]:
    """Build the full redacted brief directly from structured request fields."""
    resolved_mode = _mode_for_request(req, mode)
    return _full_dispatch_fields(
        {
            "message": req.message,
            "files": list(req.files),
            "constraints": req.constraints,
            "acceptance": req.acceptance,
            "mode": resolved_mode,
        },
        fallback_mode=resolved_mode,
    )


def _call_id_matches(
    payload: Mapping[str, Any], ev: Any, origin_call_id: str
) -> bool:
    if str(payload.get("call_id") or "") == origin_call_id:
        return True
    if str(payload.get("operation_id") or "") == origin_call_id:
        return True
    return origin_call_id == f"message_{ev.turn}_{ev.step}"


def _iter_candidate_calls(events: Sequence[Any], origin_call_id: str) -> Any:
    if not origin_call_id:
        return
    for ev in reversed(events):
        if ev.event_type == EventType.TOOL_CALL:
            if _call_id_matches(ev.payload, ev, origin_call_id):
                yield ev.payload
        elif ev.event_type == EventType.ASSISTANT_MESSAGE:
            msg = ev.payload.get("message")
            calls = (
                msg.get("tool_calls", ())
                if isinstance(msg, Mapping)
                else ()
            )
            for call in reversed(list(calls)):
                if isinstance(call, Mapping) and _call_id_matches(
                    call, ev, origin_call_id
                ):
                    yield call


def _full_dispatch_fields(
    args: Mapping[str, Any], *, fallback_mode: str
) -> dict[str, Any]:
    goal = str(args.get("message") or args.get("goal") or "")
    raw_files = args.get("files")
    files = (
        [str(x).strip() for x in raw_files if str(x).strip()]
        if isinstance(raw_files, (list, tuple))
        else []
    )
    constraints = str(args.get("constraints") or "")
    acceptance = str(args.get("acceptance") or "")
    mode = str(args.get("mode") or "").strip()
    wait = args.get("wait")
    if not mode and isinstance(wait, bool):
        mode = "sync" if wait else "async"
    return {
        "goal": redact_display_text(goal)[:_FULL_GOAL_CHARS],
        "files": [redact_display_text(f)[:1024] for f in files[:200]],
        "constraints": redact_display_text(constraints)[:_FULL_SECTION_CHARS],
        "acceptance": redact_display_text(acceptance)[:_FULL_SECTION_CHARS],
        "mode": mode or fallback_mode,
        "truncated": (
            len(goal) > _FULL_GOAL_CHARS
            or len(constraints) > _FULL_SECTION_CHARS
            or len(acceptance) > _FULL_SECTION_CHARS
        ),
        "source": "tool_call",
    }


def recover_dispatch_brief(
    events: Sequence[Any],
    *,
    origin_call_id: str,
    fallback_prompt: str,
    mode: str = "",
) -> dict[str, Any]:
    """Recover exact dispatch args from parent tool call, or tail-parse."""
    for call in _iter_candidate_calls(events, origin_call_id):
        name = str(call.get("name") or "")
        if name and name not in ("message_peer", "dispatch_task"):
            continue
        try:
            args = json.loads(str(call.get("arguments") or "{}"))
        except ValueError:
            continue
        if isinstance(args, Mapping):
            return _full_dispatch_fields(args, fallback_mode=mode)
    parsed = parse_dispatch_prompt(fallback_prompt)
    return {
        "goal": redact_display_text(parsed["goal"])[:_FULL_GOAL_CHARS],
        "files": [
            redact_display_text(f)[:1024] for f in parsed["files"][:200]
        ],
        "constraints": redact_display_text(parsed["constraints"])[
            :_FULL_SECTION_CHARS
        ],
        "acceptance": redact_display_text(parsed["acceptance"])[
            :_FULL_SECTION_CHARS
        ],
        "mode": mode,
        "truncated": len(parsed["goal"]) > _FULL_GOAL_CHARS,
        "source": "prompt",
    }


def _strip_turn_envelope(prompt: str) -> str:
    """Drop leading [RuntimeContext]/[MessageContext]/[QueueReminder] headers."""
    rest = prompt.lstrip()
    while rest.startswith("[RuntimeContext:") or rest.startswith("[MessageContext]"):
        if rest.startswith("[RuntimeContext:"):
            nl = rest.find("\n")
            if nl < 0:
                return ""
            rest = rest[nl + 1 :].lstrip()
            continue
        end = rest.find("\n\n")
        if end < 0 or "\nfrom:" not in rest[:end]:
            break
        rest = rest[end + 2 :].lstrip()
        if rest.startswith("[QueueReminder]"):
            qend = rest.find("\n\n")
            rest = rest[qend + 2 :].lstrip() if qend >= 0 else ""
    return rest


def _board_title(prompt: str) -> str:
    """Flatten and redact a dispatch goal into a single-line board title."""
    cleaned_prompt = _strip_turn_envelope(prompt)
    goal = parse_dispatch_prompt(cleaned_prompt)["goal"] or cleaned_prompt
    for marker in ("\n\n[Files]", "\n\n[Constraints]", "\n\n[Acceptance]"):
        idx = goal.find(marker)
        if idx > 0:
            goal = goal[:idx]
    flat = " ".join(str(goal).split())
    clipped, _ = _clip_preview(flat, _BOARD_TITLE_CHARS)
    return clipped


def _is_worker_dispatch(task: Any) -> bool:
    if task.kind != TaskKind.DISPATCH:
        return False
    if str(task.specialist) == SpecialistId.MAIN.value:
        return False
    origin = str(task.origin_call_id or "")
    return not (
        task.task_id.startswith("peer_reply_")
        or origin.startswith("peer_reply_")
    )


def _is_hidden_spec(spec: str, hidden_specialists: frozenset[str]) -> bool:
    return spec == WISH_SPECIALIST or spec in hidden_specialists


def _merge_card_agents(
    card_agents: Sequence[Any],
    snapshots: Mapping[str, Sequence[Any]],
    *,
    tk: str,
    focus: str,
    hidden_specialists: frozenset[str],
) -> list[dict[str, Any]]:
    agents = [
        {
            "specialist": str(t.specialist),
            "session_id": t.session_id,
            "task_id": t.task_id,
            "status": t.status.value,
            "focused": str(t.specialist) == focus,
        }
        for t in card_agents
        if not _is_hidden_spec(str(t.specialist), hidden_specialists)
    ]
    for agent in agents:
        spec = str(agent["specialist"])
        local_queue = [
            snap for snap in snapshots.get(spec, ())
            if snap.task.thread_key == tk
        ]
        local_running = next(
            (s.task for s in local_queue if s.task.status == TaskStatus.RUNNING),
            None,
        )
        if local_running is not None:
            agent["status"] = "running"
            agent["task_id"] = local_running.task_id
            if local_running.session_id:
                agent["session_id"] = local_running.session_id
        remote_running = next(
            (
                s.task
                for s in snapshots.get(spec, ())
                if s.task.status == TaskStatus.RUNNING
                and s.task.thread_key != tk
            ),
            None,
        )
        if remote_running is not None:
            agent["global_status"] = "running"
            agent["parallel_elsewhere"] = True
            agent["running_thread_key"] = remote_running.thread_key
            if local_running is None:
                agent["busy_elsewhere"] = True
                flat = " ".join(str(remote_running.prompt or "").split())
                agent["running_preview"], _ = _clip_preview(flat, 80)
        local_queued = 0
        first_local_pos = 0
        for idx, snap in enumerate(local_queue, start=1):
            if snap.task.status == TaskStatus.QUEUED:
                local_queued += 1
                if not first_local_pos:
                    first_local_pos = idx
        if first_local_pos:
            agent["queue_position"] = first_local_pos
            agent["ahead_count"] = first_local_pos - 1
        if local_queued:
            agent["local_queued_count"] = local_queued
    if focus not in {str(a["specialist"]) for a in agents}:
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


async def build_card_agents(
    ledger: Any,
    tk: str,
    *,
    focus: str = "main",
    hidden_specialists: frozenset[str] = frozenset(),
    prefetched_card_agents: Sequence[Any] | None = None,
    prefetched_queues: Mapping[str, Sequence[Any]] | None = None,
) -> list[dict[str, Any]]:
    """Snapshot card specialists enriched with per-session queue presence."""
    card_agents = (
        list(prefetched_card_agents)
        if prefetched_card_agents is not None
        else await ledger.get_card_agents(tk)
    )
    worker_specs = sorted(
        {
            str(t.specialist)
            for t in card_agents
            if str(t.specialist) != "main"
            and not _is_hidden_spec(str(t.specialist), hidden_specialists)
        }
    )
    if prefetched_queues is not None and all(
        s in prefetched_queues for s in worker_specs
    ):
        snapshots = prefetched_queues
    else:
        snapshots = (
            await ledger.list_team_queue_snapshots(
                worker_specs, limit=_AGENT_QUEUE_LIMIT
            )
            if worker_specs
            else {}
        )
    return _merge_card_agents(
        card_agents,
        snapshots,
        tk=tk,
        focus=focus,
        hidden_specialists=hidden_specialists,
    )


def format_cross_card_inflight(
    tasks: Sequence[Any],
    *,
    specialist: str,
    thread_key: str,
) -> str:
    """Objective cross-card in-flight notice; no intent guessing."""
    foreign = [
        t for t in tasks
        if t.kind != TaskKind.CONSULT
        and t.status in TASK_EXECUTABLE_STATUSES
        and t.thread_key != thread_key
    ]
    if not foreign:
        return ""
    cards = len({t.thread_key for t in foreign})
    flat = " ".join(str(foreign[0].prompt or "").split())
    preview, _ = _clip_preview(redact_display_text(flat), 64)
    preview = preview.replace("`", "'")
    tail = f"，最近：`{preview}`" if preview else ""
    return (
        f"\n\n提示：{specialist} 另在 {cards} 张卡有 "
        f"{len(foreign)} 个任务在途{tail}，注意错开文件分工。"
    )


async def build_dispatch_board(
    ledger: Any,
    thread_key: str,
    *,
    hidden_specialists: frozenset[str] = frozenset(),
    prefetched_queues: Mapping[str, Sequence[Any]] | None = None,
    include_started_at: bool = True,
    focus: str = "main",
    include_agents: bool = False,
    prefetched_open_tasks: Sequence[Any] | None = None,
    prefetched_card_agents: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Snapshot open worker dispatches with per-session queue ranks."""
    open_tasks = (
        tuple(prefetched_open_tasks)
        if prefetched_open_tasks is not None
        else await ledger.list_open_card_tasks(thread_key)
    )
    running = 0
    queued = 0
    waiting = 0
    active_specs: set[str] = set()
    candidates: list[Any] = []
    worker_specs: set[str] = set()
    parent_specs: dict[str, str] = {}
    for task in open_tasks:
        spec = str(task.specialist)
        parent_specs[task.task_id] = spec
        if task.kind == TaskKind.CONSULT or _is_hidden_spec(
            spec, hidden_specialists
        ):
            continue
        if task.status == TaskStatus.RUNNING:
            running += 1
            active_specs.add(spec)
        elif task.status == TaskStatus.QUEUED:
            queued += 1
        elif task.status == TaskStatus.NEED_DECISION:
            waiting += 1
        if task.status != TaskStatus.BLOCKED and _is_worker_dispatch(task):
            candidates.append(task)
            worker_specs.add(spec)

    card_agents = (
        (
            list(prefetched_card_agents)
            if prefetched_card_agents is not None
            else await ledger.get_card_agents(thread_key)
        )
        if include_agents
        else ()
    )
    if include_agents:
        for t in card_agents:
            spec = str(t.specialist)
            if spec != "main" and not _is_hidden_spec(
                spec, hidden_specialists
            ):
                worker_specs.add(spec)
    snapshots: Mapping[str, Sequence[Any]] = prefetched_queues or {}
    missing_specs = sorted(worker_specs - set(snapshots))
    if missing_specs:
        limit = _AGENT_QUEUE_LIMIT if include_agents else _BOARD_QUEUE_LIMIT
        extra = await ledger.list_team_queue_snapshots(
            missing_specs, limit=limit
        )
        if isinstance(prefetched_queues, dict):
            prefetched_queues.update(extra)
        else:
            snapshots = {**snapshots, **extra}
    started_ids = [
        t.task_id for t in candidates if t.status != TaskStatus.QUEUED
    ]
    started_at_map: dict[str, str] = {}
    if include_started_at and started_ids:
        task_evs = await ledger.list_output_events_for_tasks(
            thread_key,
            started_ids,
            include_thread_events=False,
            kinds=("state_sync",),
        )
        for ev in task_evs:
            if (
                ev.kind == "state_sync"
                and isinstance(ev.payload, Mapping)
                and ev.payload.get("state") == "running"
                and ev.task_id not in started_at_map
            ):
                started_at_map[ev.task_id] = str(
                    ev.payload.get("started_at") or ev.created_at or ""
                )
    items: list[dict[str, Any]] = []
    for task in candidates:
        spec = str(task.specialist)
        queue = [
            s for s in snapshots.get(spec, ())
            if s.task.thread_key == thread_key
        ]
        queue_pos = 0
        ahead = 0
        running_preview = ""
        sender = ""
        for idx, snap in enumerate(queue):
            cur = snap.task
            if cur.task_id == task.task_id:
                queue_pos = idx + 1
                ahead = idx
                if snap.parent is not None:
                    sender = str(snap.parent.specialist)
            if idx == 0 and cur.status == TaskStatus.RUNNING:
                if cur.task_id != task.task_id:
                    flat = " ".join(_strip_turn_envelope(str(cur.prompt or "")).split())
                    running_preview, _ = _clip_preview(
                        flat, _BOARD_TITLE_CHARS
                    )
        if not sender:
            sender = parent_specs.get(str(task.parent_task_id or ""), "main")
        parsed = parse_dispatch_prompt(task.prompt)
        is_queued = task.status == TaskStatus.QUEUED
        started_at = ""
        if not is_queued and include_started_at:
            started_at = started_at_map.get(task.task_id, task.created_at)
        items.append(
            {
                "task_id": task.task_id,
                "parent_task_id": task.parent_task_id or "",
                "specialist": spec,
                "sender_specialist": sender or "main",
                "status": task.status.value,
                "report_status": (
                    task.report_status.value if task.report_status else ""
                ),
                "mode": "async" if task.async_wait else "sync",
                "title": _board_title(task.prompt),
                "files": [
                    redact_display_text(f)[:_FILE_PREVIEW_CHARS]
                    for f in parsed["files"][:_FILES_PREVIEW_COUNT]
                ],
                "created_at": task.created_at,
                "started_at": started_at,
                "updated_at": task.updated_at,
                "summary_preview": redact_display_text(
                    str(task.summary or "")[:600]
                ),
                "queue_position": queue_pos if is_queued and queue_pos else 0,
                "ahead_count": ahead if is_queued and queue_pos else 0,
                "busy_elsewhere": False,
                "running_preview": running_preview,
            }
        )
    out: dict[str, Any] = {
        "dispatch_tasks": items,
        "thread_activity": {
            "running": running,
            "queued": queued,
            "waiting": waiting,
            "specs": sorted(active_specs),
        },
    }
    if include_agents:
        out["agents"] = _merge_card_agents(
            card_agents,
            snapshots,
            tk=thread_key,
            focus=focus,
            hidden_specialists=hidden_specialists,
        )
    return out
