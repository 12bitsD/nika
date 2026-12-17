"""Core domain enums, immutable value objects, and nextloop version gate.

Spec / Ownership:
- Single source of truth for IngressSource, ApprovalScope, StateSyncState,
  ReplyKind, TaskKind, SpecialistId, TaskStatus, ReportStatus, ReplyTarget,
  IngressEnvelope, SessionIdentity, AttachmentRef, SpeakerContext,
  ControlAction, and OutputEvent.
- Normalizes string whitespace and enforces structural invariants at
  construction time so downstream ledger/scheduler code never re-validates.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal

from nextloop import API_VERSION, EVENT_SCHEMA_VERSION, HarnessError

EXPECTED_NEXTLOOP_API = "1.3.3"
EXPECTED_EVENT_SCHEMA = "1.1"

DEVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
MAX_DEVICE_NAME_LEN = 64


def normalize_requested_device(raw: Any) -> str | None:
    """Validate an optional device selector at an entry boundary.

    Returns ``None`` when omitted, ``"local"`` for empty/local aliases, or the
    validated remote device name. Raises ``ValueError`` on any invalid input.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("device must be a string")
    if len(raw) > MAX_DEVICE_NAME_LEN:
        raise ValueError("device name exceeds 64 characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("device contains control characters")
    name = raw.strip()
    if name in ("", "local"):
        return "local"
    if not DEVICE_NAME_RE.fullmatch(name) or name.startswith("-"):
        raise ValueError(f"invalid device name: {raw!r}")
    return name

QUEUE_DELETED_MARKER = "queue_deleted"
QUEUE_STEERED_MARKER = "queue_steered"
QUEUE_TOMBSTONE_MARKERS = frozenset(
    {QUEUE_DELETED_MARKER, QUEUE_STEERED_MARKER}
)

CONSULT_FORBIDDEN_TOOLS = frozenset(
    {
        "write",
        "edit",
        "bash",
        "job_ctl",
        "git_host_push",
        "device_link",
        "device_transfer",
        "pocket",
        "lark_full",
        "wiki_propose_or_write",
        "schedule_ctl",
        "watch_ctl",
        "session_ctl",
        "message_peer",
        "team_ctl",
        "tool_manage",
        "skill_manage",
    }
)
CONSULT_GUARDED_TOOLS = frozenset(
    {"wiki", "feishu_doc", "report_task", "consult_peer"}
)
MAX_ASYNC_WAKE_RETRIES = 2
ORCHESTRATION_TOOLS = (
    "message_peer",
    "report_task",
    "consult_peer",
    "team_ctl",
)

AttachmentKind = Literal["image", "audio", "file"]
OutputEventKind = Literal[
    "task_started",
    "step",
    "text_delta",
    "attachment",
    "need_decision",
    "state_sync",
    "title_updated",
    "agent_report",
    "final",
    "error",
]


def verify_nextloop_version(
    *,
    api_version: str = API_VERSION,
    event_schema: str = EVENT_SCHEMA_VERSION,
) -> None:
    if api_version != EXPECTED_NEXTLOOP_API:
        raise HarnessError(
            f"nextloop API mismatch: expected {EXPECTED_NEXTLOOP_API}, "
            f"got {api_version}"
        )
    if event_schema != EXPECTED_EVENT_SCHEMA:
        raise HarnessError(
            f"event schema mismatch: expected {EXPECTED_EVENT_SCHEMA}, "
            f"got {event_schema}"
        )


def _normalize_required(obj: object, attr: str) -> None:
    raw = getattr(obj, attr)
    cleaned = str(raw).strip()
    if not cleaned:
        raise ValueError(f"{attr} must be non-empty")
    object.__setattr__(obj, attr, cleaned)


def _normalize_optional(obj: object, attr: str) -> None:
    object.__setattr__(obj, attr, str(getattr(obj, attr)).strip())


class IngressSource(StrEnum):
    FEISHU = "feishu"
    FEISHU_DM = "feishu_dm"
    FEISHU_THREAD = "feishu_thread"
    FEISHU_COMMENT = "feishu_comment"
    WEB = "web"
    CRON = "cron"
    POCKET = "pocket"
    MCP = "mcp"


class ApprovalScope(StrEnum):
    PLAN_APPROVAL = "plan_approval"
    GIT_HOST_PUSH = "git_host_push"
    LARK_HIGH_RISK = "lark_high_risk"
    WIKI_CURATE = "wiki_curate"
    DANGEROUS_BASH = "dangerous_bash"


class StateSyncState(StrEnum):
    STOPPED = "stopped"
    DECIDED = "decided"
    STEERED = "steered"
    QUEUED = "queued"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    ARCHIVED = "archived"
    SWITCHED = "switched"
    RESUMED = "resumed"
    NOTICE = "notice"
    QUEUE_UPDATED = "queue_updated"


class ReplyKind(StrEnum):
    FEISHU_CARD = "feishu_card"
    FEISHU_COMMENT = "feishu_comment"
    WEB_ONLY = "web_only"
    POCKET_CALLBACK = "pocket_callback"
    CRON_NOTIFY = "cron_notify"


class TaskKind(StrEnum):
    INGRESS = "ingress"
    DISPATCH = "dispatch"
    CONSULT = "consult"


class SpecialistId(StrEnum):
    MAIN = "main"
    TOP_TALENT = "top_talent"
    CODER = "coder"
    DOC_RESEARCH = "doc_research"
    EVAL = "eval"


@dataclass(frozen=True)
class PeerMessageRequest:
    """Validated message_peer request queued for one specialist."""

    specialist: SpecialistId | str
    message: str = ""
    files: tuple[str, ...] = ()
    constraints: str = ""
    acceptance: str = ""
    wait: bool = False
    cancel_task_id: str = ""
    clear_context: bool = False

    def __post_init__(self) -> None:
        message = self.message.strip()
        cancel_id = self.cancel_task_id.strip()
        if not message and not cancel_id:
            raise ValueError("message or cancel_task_id must be non-empty")
        cleaned_files = tuple(
            str(item).strip() for item in self.files if str(item).strip()
        )
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "files", cleaned_files)
        object.__setattr__(self, "constraints", self.constraints.strip())
        object.__setattr__(self, "acceptance", self.acceptance.strip())
        object.__setattr__(self, "cancel_task_id", cancel_id)

    def render_prompt(self) -> str:
        """Render structured peer message; preserves plain message when minimal."""
        if not (self.files or self.constraints or self.acceptance):
            return self.message
        sections = [self.message]
        if self.files:
            file_lines = "\n".join(f"- {path}" for path in self.files)
            sections.append(f"[Files]\n{file_lines}")
        if self.constraints:
            sections.append(f"[Constraints]\n{self.constraints}")
        if self.acceptance:
            sections.append(f"[Acceptance]\n{self.acceptance}")
        return "\n\n".join(sections)


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    NEED_DECISION = "need_decision"
    BLOCKED = "blocked"
    INTERRUPTED = "interrupted"
    DONE = "done"
    FAILED = "failed"


TASK_EXECUTABLE_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.QUEUED, TaskStatus.RUNNING}
)
TASK_WAITING_APPROVAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.NEED_DECISION}
)
TASK_OPEN_STATUSES: frozenset[TaskStatus] = (
    TASK_EXECUTABLE_STATUSES | TASK_WAITING_APPROVAL_STATUSES
)
TASK_TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.DONE,
        TaskStatus.FAILED,
        TaskStatus.INTERRUPTED,
        TaskStatus.BLOCKED,
    }
)

assert TASK_OPEN_STATUSES.isdisjoint(TASK_TERMINAL_STATUSES)
assert frozenset(TaskStatus) == TASK_OPEN_STATUSES | TASK_TERMINAL_STATUSES


class ReportStatus(StrEnum):
    DONE = "done"
    NEED_DECISION = "need_decision"
    BLOCKED = "blocked"
    HANDOFF = "handoff"
    DISPATCHED = "dispatched"


class ControlActionKind(StrEnum):
    SEND = "send"
    STEER = "steer"
    STOP = "stop"
    STOP_TASK = "stop_task"
    DECIDE = "decide"
    ARCHIVE = "archive"
    UNARCHIVE = "unarchive"
    SWITCH = "switch"
    SWITCH_MODEL = "switch_model"
    RESUME = "resume"
    RETRY = "retry"
    PLAN = "plan"
    QUEUE_EDIT = "queue_edit"
    QUEUE_DELETE = "queue_delete"
    QUEUE_STEER = "queue_steer"
    COMPACT = "compact"
    CLEAR = "clear"


def normalize_source(raw: IngressSource | str) -> str:
    """Normalize an extensible ingress source identifier."""
    cleaned = str(raw).strip().lower()
    if not cleaned:
        raise ValueError("source must be non-empty")
    return cleaned


def parse_specialist(raw: SpecialistId | str) -> SpecialistId | str:
    """Return built-in SpecialistId when known, or normalized custom role."""
    if isinstance(raw, SpecialistId):
        return raw
    cleaned = str(raw).strip()
    if not cleaned:
        raise ValueError("specialist must be non-empty")
    try:
        return SpecialistId(cleaned)
    except ValueError:
        return cleaned


@dataclass(frozen=True)
class AttachmentRef:
    """Normalized inbound or outbound attachment metadata."""

    attachment_id: str
    kind: AttachmentKind
    filename: str
    mime_type: str
    size_bytes: int
    local_path: str
    transcript: str = ""

    def __post_init__(self) -> None:
        _normalize_required(self, "attachment_id")
        _normalize_required(self, "filename")
        _normalize_required(self, "mime_type")
        _normalize_required(self, "local_path")
        _normalize_optional(self, "transcript")
        if self.size_bytes < 0:
            raise ValueError("size_bytes must be non-negative")


@dataclass(frozen=True)
class SpeakerContext:
    """Authenticated speaker identity used for allowlist and group isolation."""

    actor_id: str
    is_owner: bool = True
    display_name: str = ""

    def __post_init__(self) -> None:
        _normalize_required(self, "actor_id")
        _normalize_optional(self, "display_name")


@dataclass(frozen=True)
class ReplyTarget:
    kind: ReplyKind
    channel_id: str = ""
    callback_url: str = ""
    callback_token: str = field(default="", repr=False)
    notify_channel_id: str = ""
    chat_id: str = ""
    root_message_id: str = ""
    thread_id: str = ""
    card_id: str = ""
    doc_token: str = ""
    comment_id: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for attr in (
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
        ):
            _normalize_optional(self, attr)
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata))
        )
        if self.kind in (ReplyKind.FEISHU_CARD, ReplyKind.FEISHU_COMMENT):
            if not self.channel_id:
                fallback = (
                    self.doc_token
                    if self.kind == ReplyKind.FEISHU_COMMENT
                    else (self.thread_id or self.chat_id)
                )
                if fallback:
                    object.__setattr__(self, "channel_id", fallback)
            _normalize_required(self, "channel_id")
        elif self.kind == ReplyKind.POCKET_CALLBACK:
            _normalize_required(self, "callback_url")
            _normalize_required(self, "callback_token")
        elif self.kind not in (ReplyKind.WEB_ONLY, ReplyKind.CRON_NOTIFY):
            raise ValueError(f"Unsupported reply kind: {self.kind}")


@dataclass(frozen=True)
class IngressEnvelope:
    event_id: str
    source: IngressSource | str
    thread_key: str
    prompt: str
    reply_target: ReplyTarget
    actor_id: str = ""
    speaker: SpeakerContext | None = None
    attachments: tuple[AttachmentRef, ...] = ()
    requested_specialist: str | None = None
    requested_workspace: str | None = None
    requested_device: str | None = None
    requested_model: str | None = None
    send_mode: str = "auto"

    def __post_init__(self) -> None:
        _normalize_required(self, "event_id")
        _normalize_required(self, "thread_key")
        _normalize_required(self, "prompt")
        _normalize_optional(self, "actor_id")
        if not isinstance(self.source, IngressSource):
            norm = normalize_source(self.source)
            try:
                object.__setattr__(self, "source", IngressSource(norm))
            except ValueError:
                object.__setattr__(self, "source", norm)
        if self.requested_specialist is not None:
            cleaned_spec = self.requested_specialist.strip()
            object.__setattr__(
                self, "requested_specialist", cleaned_spec or None
            )
        if self.requested_workspace is not None:
            cleaned_ws = self.requested_workspace.strip()
            object.__setattr__(self, "requested_workspace", cleaned_ws or None)
        if self.requested_device is not None:
            object.__setattr__(
                self,
                "requested_device",
                normalize_requested_device(self.requested_device),
            )
        if self.requested_model is not None:
            cleaned_model = self.requested_model.strip()
            object.__setattr__(self, "requested_model", cleaned_model or None)
        cleaned_mode = self.send_mode.strip().lower()
        if cleaned_mode not in ("auto", "steer", "queue"):
            raise ValueError(
                f"send_mode must be auto, steer, or queue; "
                f"got {self.send_mode!r}"
            )
        object.__setattr__(self, "send_mode", cleaned_mode)


@dataclass(frozen=True)
class IngestOutcome:
    """Result of routing one ingress envelope through the scheduler."""

    task_id: str
    steered: bool = False
    duplicate: bool = False
    queued: bool = False


@dataclass(frozen=True)
class ControlAction:
    """Unified control operation across Feishu, Web, Pocket, and Cron."""

    action: ControlActionKind
    thread_key: str
    source: str
    actor_id: str = ""
    text: str = ""
    approval_id: str = ""
    decision: str = ""
    target: str = ""
    specialist: str = ""
    event_id: str = ""
    idempotency_key: str = ""

    def __post_init__(self) -> None:
        _normalize_required(self, "thread_key")
        object.__setattr__(self, "source", normalize_source(self.source))
        _normalize_optional(self, "actor_id")
        _normalize_optional(self, "text")
        _normalize_optional(self, "approval_id")
        _normalize_optional(self, "decision")
        _normalize_optional(self, "target")
        _normalize_optional(self, "specialist")
        _normalize_optional(self, "event_id")
        _normalize_optional(self, "idempotency_key")


@dataclass(frozen=True)
class OutputEvent:
    """Monotonically sequenced real-time output event for SSE and card sync."""

    seq: int
    thread_key: str
    task_id: str
    session_id: str
    specialist: str
    kind: OutputEventKind
    payload: Mapping[str, Any]
    created_at: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "payload", MappingProxyType(dict(self.payload))
        )


@dataclass(frozen=True)
class SessionIdentity:
    session_id: str
    task_id: str
    specialist: SpecialistId | str
    kind: TaskKind
    depth: int = 0

    def __post_init__(self) -> None:
        _normalize_required(self, "session_id")
        _normalize_required(self, "task_id")
        object.__setattr__(
            self, "specialist", parse_specialist(self.specialist)
        )
        if self.depth not in (0, 1):
            raise ValueError(f"depth must be 0 or 1, got {self.depth}")


RESERVED_SLASH_NAMES = frozenset({
    "new",
    "stop",
    "wish",
    "btw",
    "agent",
    "model",
    "ws",
    "rename",
    "set-home",
    "plan",
    "rewind",
    "files",
    "search",
    "archive",
    "help",
    "theme",
    "sessions",
    "dashboard",
    "clear",
})

_BTW_SESSIONS: set[str] = set()


def is_btw_session(session_id: str) -> bool:
    return session_id in _BTW_SESSIONS or session_id.startswith("btw_")


@dataclass(frozen=True)
class UsageEvent:
    """Recorded token usage and estimated USD cost for one model completion."""

    specialist: str
    provider_name: str
    model_id: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    est_cost_usd: float
    thread_key: str = ""
    task_id: str = ""
    watch_id: str = ""
    session_id: str = ""
    purpose: str = "inference"
    status: str = "success"
    error_kind: str = ""
    ttft_ms: float = 0.0
    latency_ms: float = 0.0


BTW_USAGE_TEXT = "用法: /btw <问题>（只读旁路快问，不打断当前主任务）"

_BTW_RE = re.compile(r"^\s*/btw(?:\s+([\s\S]*))?$", re.IGNORECASE)


def is_btw_prompt(raw: str) -> bool:
    return bool(_BTW_RE.match(raw))


def extract_btw_body(raw: str) -> str:
    match = _BTW_RE.match(raw)
    return (match.group(1) or "").strip() if match else raw.strip()


class BtwBusyError(RuntimeError):
    """Per-thread or global `/btw` concurrency limit reached (HTTP 429)."""


class BtwClosedError(RuntimeError):
    """Scheduler is shutting down."""


ALL_DECLARED_TOOLS: tuple[str, ...] = (
    "wiki",
    "wiki_locate",
    "wiki_read",
    "wiki_propose_or_write",
    "read",
    "write",
    "edit",
    "grep",
    "bash",
    "git_host_push",
    "feishu_doc",
    "lark_read",
    "lark_full",
    "pocket",
    "session_ctl",
    "shard_merge",
    "search_trace",
    "schedule_ctl",
    "watch_ctl",
    *ORCHESTRATION_TOOLS,
    "tool_manage",
    "skill_manage",
    "device_link",
    "device_transfer",
    "worktree_ctl",
    "job_ctl",
    "memory_ctl",
)
