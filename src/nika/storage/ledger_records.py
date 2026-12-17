"""Ledger records, SQLite row decoding, and approval-scope codecs."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from nika.contracts import (
    ApprovalScope,
    OutputEvent,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
    parse_specialist,
)
from nika.error_view import redact_display_text
from nika.redaction import redact_secrets

SCHEMA_VERSION = 22
STOP_REASON_USER = "user_stop"
STOP_REASON_REJECT = "approval_reject"
STOP_REASON_PARENT_CANCEL = "parent_cancel"
THREAD_TITLE_MAX = 20
THREAD_GROUP_NAME_MAX = 20
APPROVAL_SCOPES = frozenset(ApprovalScope)

_APPROVAL_DENIAL_PATTERNS = (
    (
        re.compile(
            r"\[NEED_DECISION\] High-risk Feishu write blocked "
            r"\(command: .+\)\. Request user approval via "
            r"report_task\(status='need_decision'\) before retrying\.",
            re.DOTALL,
        ),
        ApprovalScope.LARK_HIGH_RISK,
    ),
    (
        re.compile(
            r"\[NEED_DECISION\] git_host_push to \S+ for '.+' requires "
            r"a server-side owner approval grant after need_decision "
            r"confirmation\.",
            re.DOTALL,
        ),
        ApprovalScope.GIT_HOST_PUSH,
    ),
    (
        re.compile(
            r"(?:\[HOOK_VETO\] )?\[NEED_DECISION\] Dangerous bash blocked "
            r"\(.+\)\. Call report_task\(status='need_decision'\) "
            r"to ask user for one-time approval\.",
            re.DOTALL,
        ),
        ApprovalScope.DANGEROUS_BASH,
    ),
    (
        re.compile(
            r"Unauthorized write outside '[^']+' in repo '[^']+': .+",
            re.DOTALL,
        ),
        ApprovalScope.WIKI_CURATE,
    ),
    (
        re.compile(
            r"Cannot overwrite '[^']+' page without explicit curate "
            r"authorization: .+",
            re.DOTALL,
        ),
        ApprovalScope.WIKI_CURATE,
    ),
)


class IngressAction(StrEnum):
    START_NEW = "start_new"
    DUPLICATE = "duplicate"
    STEER_ACTIVE = "steer_active"
    RESUME_DECISION = "resume_decision"


@dataclass(frozen=True)
class SettlePolicy:
    """How a delivered task updates thread ownership and handoff routing."""

    release_thread: bool = True
    promote_handoff: bool = False


@dataclass(frozen=True)
class TaskRecord:
    """Immutable snapshot of one row in the tasks table."""

    task_id: str
    session_id: str
    parent_task_id: str | None
    origin_event_id: str | None
    origin_call_id: str | None
    thread_key: str
    kind: TaskKind
    specialist: SpecialistId | str
    depth: int
    status: TaskStatus
    report_status: ReportStatus | None
    prompt: str
    reply_target: ReplyTarget | None
    summary: str | None
    final_message_id: str | None
    created_at: str
    updated_at: str
    pending_approval_scope: str = ""
    live_card_id: str | None = None
    handoff_target: str = ""
    async_wait: bool = False
    reply_delivered_at: str | None = None
    watch_id: str | None = None
    plan_taint: bool = False
    plan_json: str = ""
    stop_reason: str = ""
    granted_approval_scope: str = ""
    waiting_approval_json: str = ""
    workspace: str = ""
    device: str = ""
    wake_retries: int = 0


_CONSULT_Q_PREFIX = "[Peer Review Question]\n"
_CONSULT_ARTIFACT_MARK = "\n\n[Artifact Under Review]"


def task_prompt_preview(task: TaskRecord, *, limit: int = 800) -> str:
    """Return a bounded display prompt without dumping full review artifacts."""
    text = task.prompt.strip()
    if task.kind == TaskKind.CONSULT and text.startswith(_CONSULT_Q_PREFIX):
        body = text[len(_CONSULT_Q_PREFIX) :]
        text = body.split(_CONSULT_ARTIFACT_MARK, 1)[0].strip()
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


@dataclass(frozen=True)
class ThreadRecord:
    """Immutable snapshot of one row in the threads table."""

    thread_key: str
    source: str
    workspace: str | None
    active_task_id: str | None
    last_session_id: str | None
    last_specialist: str | None
    last_task_id: str | None
    archived_at: str | None
    dreamed_at: str | None
    exported_at: str | None
    purged_at: str | None
    last_output_seq: int
    updated_at: str
    focus_specialist: str = "main"
    custom_title: str = ""
    group_id: str | None = None
    sort_order: int = 0
    forked_from_thread_key: str | None = None
    forked_from_task_id: str | None = None
    execution_mode: str = "normal"
    last_read_seq: int = 0
    device: str = "local"
    epoch: str = ""


@dataclass(frozen=True)
class DreamingSessionRef:
    """One (thread, session) unit awaiting per-session Dreaming digestion."""

    thread_key: str
    session_id: str
    source: str


@dataclass(frozen=True)
class ThreadActivity:
    """Derived open-task presence for one card (independent of single-slot lock)."""

    running: int = 0
    queued: int = 0
    waiting: int = 0
    running_specs: tuple[str, ...] = ()

    @property
    def state(self) -> str:
        if self.running > 0:
            return "running"
        if self.waiting > 0:
            return "waiting"
        if self.queued > 0:
            return "queued"
        return "idle"

    @property
    def active(self) -> bool:
        return bool(self.running or self.queued or self.waiting)


@dataclass(frozen=True)
class ThreadGroupRecord:
    """Immutable snapshot of one sidebar session group."""

    group_id: str
    name: str
    sort_order: int
    collapsed: bool
    created_at: str
    thread_count: int = 0
    active_count: int = 0
    total_count: int = 0


@dataclass(frozen=True)
class ThreadTitleMatch:
    """A thread matched by custom/auto title with its resumable session_id."""

    thread: ThreadRecord
    title: str
    session_id: str


def truncate_thread_title(text: str, *, limit: int = THREAD_TITLE_MAX) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def normalize_custom_title(raw: str) -> str:
    cleaned = " ".join(raw.split())
    if len(cleaned) > THREAD_TITLE_MAX:
        raise ValueError(f"会话标题最长 {THREAD_TITLE_MAX} 个字符")
    return cleaned


def normalize_group_name(raw: str) -> str:
    stripped = raw.strip()
    if not stripped or len(stripped) > THREAD_GROUP_NAME_MAX:
        raise ValueError("invalid_group_name")
    return " ".join(stripped.split())


def auto_title_from_prompt(prompt: str) -> str:
    for line in prompt.splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned in ("[Quoted Message]", "None"):
            continue
        if cleaned.startswith(("[Attachments", "[附件]")):
            continue
        return truncate_thread_title(cleaned)
    return ""


def redacted_auto_title(prompt: str) -> str:
    """Canonical display title derived from a thread's first prompt.

    Every surface that shows a session title (`/api/threads`, `/history`,
    `/history/sync`, `PUT /title`, panels) must go through this one helper:
    the two redactors mask different shapes (`redact_secrets` catches URI
    credentials and provider key prefixes, `redact_display_text` catches
    cookie/authorization/env KV pairs), so calling one from each side made
    list and history titles drift apart on secret-like prompts.
    """
    return auto_title_from_prompt(
        redact_display_text(redact_secrets(prompt))
    )


def display_thread_title(thread: ThreadRecord, auto_title: str = "") -> str:
    if thread.custom_title:
        return thread.custom_title
    return truncate_thread_title(auto_title) if auto_title else ""


@dataclass(frozen=True)
class ScheduleRecord:
    """Immutable snapshot of one row in the local schedules table."""

    schedule_id: str
    kind: str
    expr: str
    prompt: str
    target_source: str
    enabled: bool
    last_run_at: str | None
    next_run_at: str
    created_at: str


WATCH_AUTONOMIES = frozenset({"read_only", "pr_only", "full"})
WATCH_STATES = frozenset(
    {
        "planning",
        "sleeping",
        "waiting_event",
        "active",
        "need_decision",
        "paused",
        "done",
        "failed",
    }
)


WATCH_TARGET_SOURCES = frozenset({"web", "feishu_dm", "cron_notify"})


def normalize_watch_target_source(
    value: object, *, default: str = "web"
) -> str:
    """Normalize a watch/schedule delivery target, rejecting unknown names."""
    raw = str(default if value is None else value).strip()
    if raw == "":
        raw = default
    if raw not in WATCH_TARGET_SOURCES:
        allowed = ", ".join(sorted(WATCH_TARGET_SOURCES))
        raise ValueError(
            f"invalid watch target_source: {raw} (allowed: {allowed})"
        )
    return raw


@dataclass(frozen=True)
class WatchRecord:
    """Immutable snapshot of one row in the watches table."""

    watch_id: str
    owner_thread_key: str
    name: str
    goal: str
    step_prompt: str
    wake_spec: dict[str, Any]
    match_expr: str
    until_expr: str
    check_spec: dict[str, Any]
    autonomy: str
    cursor: dict[str, Any]
    work_keys: dict[str, Any]
    standing_notes: list[str]
    state: str
    next_check_at: str | None
    lease_task_id: str | None
    lease_until: str | None
    dirty: bool
    wake_reasons: list[str]
    last_receipt: dict[str, Any]
    wake_count: int
    max_wakes: int
    tokens_used: int
    token_budget: int
    consecutive_failures: int
    created_at: str
    updated_at: str
    schedule_id: str | None = None
    target_source: str = ""
    last_run_at: str | None = None


@dataclass(frozen=True)
class WatchEventRecord:
    """Immutable snapshot of one deduplicated row in watch_events."""

    event_id: str
    dedup_key: str
    source: str
    kind: str
    watch_id: str
    payload: dict[str, Any]
    created_at: str
    row_id: int = 0


@dataclass(frozen=True)
class SearchHit:
    """One redacted message/tool search hit with plain-text highlight bounds."""

    doc_id: int
    thread_key: str
    task_id: str
    session_id: str
    specialist: str
    kind: str
    turn: int
    step: int
    event_seq: int
    occurred_at: str
    truncated: bool
    snippet: str
    hl_start: int
    hl_end: int
    source: str = ""
    thread_title: str = ""


@dataclass(frozen=True)
class IngressDecision:
    """Ledger routing decision for an inbound event."""

    action: IngressAction
    task: TaskRecord | None
    superseded_task_id: str = ""


@dataclass(frozen=True)
class ChildTaskSpec:
    """Unified creation spec for ingress, dispatch, consult, and handoff tasks."""

    parent_task_id: str | None
    origin_event_id: str | None
    origin_call_id: str | None
    thread_key: str
    kind: TaskKind
    specialist: SpecialistId | str
    depth: int
    prompt: str
    reply_target: ReplyTarget | None = None
    async_wait: bool = False
    workspace: str | None = None
    device: str | None = None


_TARGET_STR_FIELDS = (
    "channel_id",
    "callback_url",
    "callback_token",
    "notify_channel_id",
    "chat_id",
    "root_message_id",
    "thread_id",
    "card_id",
    "doc_token",
    "comment_id",
)


def _encode_target(target: ReplyTarget | None) -> str | None:
    if target is None:
        return None
    payload: dict[str, Any] = {
        "kind": target.kind.value,
        **{f: getattr(target, f) for f in _TARGET_STR_FIELDS},
        "metadata": dict(target.metadata),
    }
    return json.dumps(payload, ensure_ascii=False)


def _decode_target(raw: str | None) -> ReplyTarget | None:
    if not raw:
        return None
    data: dict[str, Any] = json.loads(raw)
    return ReplyTarget(
        kind=ReplyKind(data["kind"]),
        metadata=dict(data.get("metadata") or {}),
        **{f: str(data.get(f, "")) for f in _TARGET_STR_FIELDS},
    )


def _validated_approval_scope(scope: str) -> str:
    normalized = scope.strip()
    if normalized and normalized not in APPROVAL_SCOPES:
        raise ValueError(f"Unsupported approval scope: {normalized}")
    return normalized


def _approval_scope_from_text(text: str) -> str:
    denial = text.strip()
    return next(
        (
            scope
            for pattern, scope in _APPROVAL_DENIAL_PATTERNS
            if pattern.fullmatch(denial)
        ),
        "",
    )


def _row_int_default(row: sqlite3.Row, key: str) -> int:
    return int(row[key] or 0) if key in set(row.keys()) else 0


def _row_to_task(row: sqlite3.Row) -> TaskRecord:
    keys = set(row.keys())
    rep = row["report_status"]
    return TaskRecord(
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        parent_task_id=row["parent_task_id"],
        origin_event_id=row["origin_event_id"],
        origin_call_id=row["origin_call_id"],
        thread_key=str(row["thread_key"]),
        kind=TaskKind(row["kind"]),
        specialist=parse_specialist(str(row["specialist"])),
        depth=int(row["depth"]),
        status=TaskStatus(row["status"]),
        report_status=ReportStatus(rep) if rep is not None else None,
        prompt=str(row["prompt"]),
        reply_target=_decode_target(row["reply_target_json"]),
        summary=row["summary"],
        final_message_id=row["final_message_id"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        pending_approval_scope=str(row["pending_approval_scope"] or ""),
        live_card_id=row["live_card_id"],
        handoff_target=str(row["handoff_target"] or ""),
        async_wait=bool(row["async_wait"]),
        reply_delivered_at=row["reply_delivered_at"],
        watch_id=str(row["watch_id"]) if row["watch_id"] else None,
        plan_taint=bool(row["plan_taint"] or 0),
        plan_json=str(row["plan_json"] or ""),
        stop_reason=(
            str(row["stop_reason"] or "") if "stop_reason" in keys else ""
        ),
        granted_approval_scope=(
            str(row["granted_approval_scope"] or "")
            if "granted_approval_scope" in keys
            else ""
        ),
        waiting_approval_json=(
            str(row["waiting_approval_json"] or "")
            if "waiting_approval_json" in keys
            else ""
        ),
        workspace=str(row["workspace"] or "") if "workspace" in keys else "",
        device=str(row["device"] or "") if "device" in keys else "",
        wake_retries=_row_int_default(row, "wake_retries"),
    )


def _row_to_thread(row: sqlite3.Row) -> ThreadRecord:
    keys = set(row.keys())
    return ThreadRecord(
        thread_key=str(row["thread_key"]),
        source=str(row["source"]),
        workspace=row["workspace"],
        active_task_id=row["active_task_id"],
        last_session_id=row["last_session_id"],
        last_specialist=row["last_specialist"],
        last_task_id=row["last_task_id"],
        archived_at=row["archived_at"],
        dreamed_at=row["dreamed_at"],
        exported_at=row["exported_at"],
        purged_at=row["purged_at"],
        last_output_seq=int(row["last_output_seq"]),
        updated_at=str(row["updated_at"]),
        focus_specialist=str(row["focus_specialist"]),
        custom_title=str(row["custom_title"] or ""),
        execution_mode=str(row["execution_mode"] or "normal"),
        device=str(row["device"] or "local") if "device" in keys else "local",
        group_id=(
            str(row["group_id"])
            if "group_id" in keys and row["group_id"]
            else None
        ),
        sort_order=(int(row["sort_order"] or 0) if "sort_order" in keys else 0),
        forked_from_thread_key=(
            row["forked_from_thread_key"]
            if "forked_from_thread_key" in keys
            else None
        ),
        forked_from_task_id=(
            row["forked_from_task_id"]
            if "forked_from_task_id" in keys
            else None
        ),
        last_read_seq=(
            max(0, int(row["last_read_seq"] or 0))
            if "last_read_seq" in keys
            else 0
        ),
        epoch=(str(row["epoch"] or "") if "epoch" in keys else ""),
    )


def _row_to_thread_group(row: sqlite3.Row) -> ThreadGroupRecord:
    keys = set(row.keys())
    return ThreadGroupRecord(
        group_id=str(row["group_id"]),
        name=str(row["name"]),
        sort_order=int(row["sort_order"]),
        collapsed=bool(row["collapsed"]),
        created_at=str(row["created_at"]),
        thread_count=int(row["thread_count"] or 0)
        if "thread_count" in keys
        else 0,
        active_count=int(row["active_count"] or 0)
        if "active_count" in keys
        else 0,
        total_count=int(row["total_count"] or 0)
        if "total_count" in keys
        else 0,
    )


def _row_to_output(row: sqlite3.Row) -> OutputEvent:
    kind: OutputEventKind = row["kind"]
    raw_payload = json.loads(str(row["payload_json"]))
    payload = (
        dict(raw_payload)
        if isinstance(raw_payload, Mapping)
        else {"legacy": raw_payload}
    )
    return OutputEvent(
        seq=int(row["seq"]),
        thread_key=str(row["thread_key"]),
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        specialist=str(row["specialist"]),
        kind=kind,
        payload=payload,
        created_at=str(row["created_at"]),
    )


def _row_to_watch(row: sqlite3.Row) -> WatchRecord:
    return WatchRecord(
        watch_id=str(row["watch_id"]),
        owner_thread_key=str(row["owner_thread_key"]),
        name=str(row["name"]),
        goal=str(row["goal"]),
        step_prompt=str(row["step_prompt"]),
        wake_spec=json.loads(str(row["wake_spec_json"] or "{}")),
        match_expr=str(row["match_expr"]),
        until_expr=str(row["until_expr"]),
        check_spec=json.loads(str(row["check_spec_json"] or "{}")),
        autonomy=str(row["autonomy"]),
        cursor=json.loads(str(row["cursor_json"] or "{}")),
        work_keys=json.loads(str(row["work_keys_json"] or "{}")),
        standing_notes=json.loads(str(row["standing_notes_json"] or "[]")),
        state=str(row["state"]),
        next_check_at=row["next_check_at"],
        lease_task_id=row["lease_task_id"],
        lease_until=row["lease_until"],
        dirty=bool(row["dirty"]),
        wake_reasons=json.loads(str(row["wake_reason_json"] or "[]")),
        last_receipt=json.loads(str(row["last_receipt_json"] or "{}")),
        wake_count=int(row["wake_count"]),
        max_wakes=int(row["max_wakes"]),
        tokens_used=int(row["tokens_used"]),
        token_budget=int(row["token_budget"]),
        consecutive_failures=int(row["consecutive_failures"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        schedule_id=(str(row["schedule_id"]) if row["schedule_id"] else None),
        target_source=str(row["target_source"] or ""),
        last_run_at=row["last_run_at"],
    )


def _schedule_pending(watch: WatchRecord) -> bool:
    if watch.state in ("paused", "done", "failed"):
        return False
    once_fired = (
        watch.wake_spec.get("kind") == "once"
        and watch.wake_count > 0
        and not watch.next_check_at
    )
    return not once_fired


def _watch_to_schedule(watch: WatchRecord) -> ScheduleRecord:
    """Project a schedule-backed Watch row to the legacy ScheduleRecord."""
    spec = watch.wake_spec
    return ScheduleRecord(
        schedule_id=str(watch.schedule_id or ""),
        kind=str(spec.get("kind") or "cron"),
        expr=str(spec.get("expr") or ""),
        prompt=watch.step_prompt,
        target_source=watch.target_source or "feishu_dm",
        enabled=_schedule_pending(watch),
        last_run_at=watch.last_run_at,
        next_run_at=watch.next_check_at or "",
        created_at=watch.created_at,
    )


def _row_to_watch_event(row: sqlite3.Row) -> WatchEventRecord:
    return WatchEventRecord(
        event_id=str(row["event_id"]),
        dedup_key=str(row["dedup_key"]),
        source=str(row["source"]),
        kind=str(row["kind"]),
        watch_id=str(row["watch_id"]),
        payload=json.loads(str(row["payload_json"] or "{}")),
        created_at=str(row["created_at"]),
        row_id=int(row["row_id"] or 0),
    )


@dataclass(frozen=True)
class OutboxRecord:
    """Durable outbound delivery intent for crash-safe retry and dedupe."""

    outbox_id: str
    thread_key: str
    task_id: str | None
    kind: str
    idempotency_key: str
    reply_target: ReplyTarget | None
    chunk_index: int
    text: str
    footer: str
    approval_brief_json: str
    alert_reason: str
    status: str
    attempts: int
    last_error: str
    external_id: str
    sent_at: str
    created_at: str
    updated_at: str
    claimed_at: str = ""


def _row_to_outbox(row: sqlite3.Row) -> OutboxRecord:
    return OutboxRecord(
        outbox_id=str(row["outbox_id"]),
        thread_key=str(row["thread_key"]),
        task_id=str(row["task_id"]) if row["task_id"] else None,
        kind=str(row["kind"]),
        idempotency_key=str(row["idempotency_key"]),
        reply_target=_decode_target(row["reply_target_json"]),
        chunk_index=int(row["chunk_index"]),
        text=str(row["text"]),
        footer=str(row["footer"] or ""),
        approval_brief_json=str(row["approval_brief_json"] or ""),
        alert_reason=str(row["alert_reason"] or ""),
        status=str(row["status"]),
        attempts=int(row["attempts"]),
        last_error=str(row["last_error"] or ""),
        external_id=str(row["external_id"] or ""),
        sent_at=str(row["sent_at"] or ""),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        claimed_at=str(row["claimed_at"] or ""),
    )
