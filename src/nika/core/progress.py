"""Channel-neutral live step tracker for Feishu cards and Web SSE."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nextloop import (
    Event,
    EventType,
    PreviewEvent,
    PreviewKind,
    TimingSource,
    ToolCallTrace,
    TraceRecord,
    TurnTrace,
)

from nika.error_view import redact_display_text

if TYPE_CHECKING:
    from nika.im.feishu import LiveStatusCardSession

logger = logging.getLogger(__name__)

_KEY_ARG_FIELDS = (
    "path",
    "command",
    "pattern",
    "query",
    "action",
    "url",
    "goal",
    "specialist",
    "target",
    "section",
    "title",
    "session_id",
    "name",
    "doc_token",
    "repo",
)


def latest_turn_events(events: Sequence[Event]) -> Sequence[Event]:
    """Slice surface events to the latest turn via binary search on ev.turn."""
    if not events:
        return events
    latest_turn = events[-1].turn
    start = bisect_left(events, latest_turn, key=lambda ev: ev.turn)
    return events[start:]


def format_duration_ms(ms: float | None) -> str:
    if ms is None or ms < 0:
        return ""
    if ms < 1000:
        return f"{max(0.1, ms / 1000):.1f}s"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join(redact_display_text(text).strip().split())
    return f"{cleaned[:limit]}…" if len(cleaned) > limit else cleaned


def _format_arg_value(val: Any, limit: int) -> str:
    if isinstance(val, str) and val.strip():
        return f"`{_truncate(val, limit)}`"
    if isinstance(val, (int, float, bool)):
        return f"`{val}`"
    return ""


def summarize_tool_args(name: str, raw_args: str, limit: int = 48) -> str:
    """Extract the single most recognizable argument for compact IM display."""
    del name
    raw = raw_args.strip()
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
    except ValueError:
        return f"`{_truncate(raw, limit)}`" if len(raw) > 2 else ""
    if not isinstance(parsed, Mapping) or not parsed:
        return ""
    for key in _KEY_ARG_FIELDS:
        formatted = _format_arg_value(parsed.get(key), limit)
        if formatted:
            return formatted
    return _format_arg_value(next(iter(parsed.values())), limit)


@dataclass
class _ToolEntry:
    name: str = ""
    args_raw: str = ""
    args_summary: str = ""
    done: bool = False
    is_error: bool = False
    duration_ms: float | None = None

    def merge_name(self, delta: str) -> None:
        if not delta:
            return
        if not self.name:
            self.name = delta
        elif self.name.endswith(delta):
            return
        elif delta.startswith(self.name):
            self.name = delta
        else:
            self.name += delta

    def label(self, *, with_mark: bool = True) -> str:
        mark = ""
        if with_mark and self.done:
            mark = "✗ " if self.is_error else "✓ "
        summary = self.args_summary or summarize_tool_args(
            self.name, self.args_raw
        )
        dur = format_duration_ms(self.duration_ms) if self.done else ""
        parts = [p for p in (f"{mark}{self.name or '…'}", summary) if p]
        line = " ".join(parts)
        return f"{line} ({dur})" if dur else line


@dataclass
class _StepEntry:
    tools: dict[int, _ToolEntry] = field(default_factory=dict)

    def merge_snapshot(self, calls: Sequence[Any]) -> None:
        for idx, call in enumerate(calls):
            entry = self.tools.setdefault(idx, _ToolEntry())
            entry.name = str(call.name)
            entry.args_raw = str(call.arguments)
            entry.args_summary = summarize_tool_args(entry.name, entry.args_raw)


class StepTracker:
    """Aggregates nextloop PreviewEvents + traces into concise IM progress."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._started_at = clock()
        self._steps: dict[int, _StepEntry] = {}
        self._current_step = 0
        self._streaming = False
        self._retry_attempt = 0
        self._compactions = 0
        self._lock = threading.Lock()

    def note_compaction(self) -> None:
        with self._lock:
            self._compactions += 1

    def _feed_delta(self, event: PreviewEvent) -> bool:
        channel = str(event.delta.get("channel", ""))
        if channel == "content" and event.delta.get("delta"):
            self._streaming = True
            return event.step == 1 and not self._steps
        if channel != "tool_call":
            return False
        self._streaming = False
        step = self._steps.setdefault(event.step, _StepEntry())
        idx = int(event.delta.get("index", 0))
        entry = step.tools.setdefault(idx, _ToolEntry())
        entry.merge_name(str(event.delta.get("name_delta", "")))
        args_delta = str(event.delta.get("arguments_delta", ""))
        if args_delta:
            entry.args_raw += args_delta
            entry.args_summary = summarize_tool_args(entry.name, entry.args_raw)
        return bool(entry.name)

    def feed(self, event: PreviewEvent) -> bool:
        with self._lock:
            kind = event.kind
            if kind == PreviewKind.ATTEMPT_STARTED:
                self._current_step = event.step
                self._streaming = False
                self._retry_attempt = event.attempt
                return True
            if kind == PreviewKind.DELTA:
                return self._feed_delta(event)
            if kind == PreviewKind.ATTEMPT_ENDED:
                if event.delta.get("will_retry"):
                    self._retry_attempt = event.attempt + 1
                    return True
                self._retry_attempt = 0
            if event.snapshot is not None and event.snapshot.tool_calls:
                step = self._steps.setdefault(event.step, _StepEntry())
                step.merge_snapshot(event.snapshot.tool_calls)
                return True
            return False

    def merge_traces(self, traces: Sequence[TraceRecord]) -> None:
        with self._lock:
            for trace in traces:
                if isinstance(trace, ToolCallTrace):
                    step = self._steps.setdefault(trace.step, _StepEntry())
                    entry = next(
                        (
                            t
                            for t in step.tools.values()
                            if t.name == trace.name and not t.done
                        ),
                        None,
                    )
                    if entry is None:
                        idx = len(step.tools)
                        entry = step.tools.setdefault(idx, _ToolEntry())
                    entry.name = trace.name
                    entry.args_summary = summarize_tool_args(
                        trace.name, trace.arguments
                    )
                    entry.done = True
                    entry.is_error = trace.is_error
                    entry.duration_ms = trace.duration_ms
                elif isinstance(trace, TurnTrace):
                    self._compactions = max(
                        self._compactions, trace.compaction_count
                    )

    def lines(self) -> tuple[str, ...]:
        with self._lock:
            out: list[str] = []
            for num in sorted(self._steps):
                tools = self._steps[num].tools
                if not tools:
                    continue
                joined = " · ".join(
                    t.label() for _, t in sorted(tools.items())
                )
                out.append(f"{num}. {joined}")
            return tuple(out[-30:])

    def status_line(self, label: str = "") -> str:
        with self._lock:
            who = f"[{label}] " if label else ""
            spent_ms = (self._clock() - self._started_at) * 1000
            elapsed = format_duration_ms(spent_ms)
            notes: list[str] = []
            if self._compactions:
                notes.append(f"已整理上下文 ×{self._compactions}")
            if self._current_step >= 15:
                notes.append(f"长任务第 {self._current_step} 步")
            suffix = f" · {' · '.join(notes)}" if notes else ""
            if self._retry_attempt >= 2:
                return (
                    f"🔄 {who}模型连接波动，正在第 {self._retry_attempt} 次重试…"
                    f"（{elapsed}）{suffix}"
                )
            step = max(1, self._current_step)
            if step == 1 and self._streaming:
                return f"✍️ {who}正在生成回复…（{elapsed}）{suffix}"
            current_tools = list(
                self._steps.get(step, _StepEntry()).tools.values()
            )
            active = next(
                (
                    t.label(with_mark=False)
                    for t in reversed(current_tools)
                    if not t.done
                ),
                "",
            )
            action = f"调用 {active}" if active else "思考中"
            return f"⏳ {who}Step {step} · {action}（{elapsed}）{suffix}"


SPECIALIST_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "main": "尼卡",
        "coder": "可达鸭",
        "doc_research": "蒜头王八",
        "top_talent": "杰尼龟",
        "eval": "耿鬼",
        "wish": "许愿星",
    }
)
_AGENT_STATUS_BADGES: Mapping[str, str] = MappingProxyType(
    {
        "running": " ●",
        "need_decision": " !",
        "failed": " ✗",
        "done": " ✓",
    }
)
_HIGH_RISK_TOOLS = frozenset(
    {"git_host_push", "lark_full", "wiki_propose_or_write", "bash"}
)


def specialist_label(spec: str) -> str:
    return SPECIALIST_LABELS.get(spec, spec)


def agent_button_label(spec: str, status: str) -> str:
    return f"{specialist_label(spec)}{_AGENT_STATUS_BADGES.get(status, '')}"


@dataclass(frozen=True)
class ApprovalBrief:
    """Structured summary of what exactly waits for owner approval."""

    scope: str = ""
    items: tuple[str, ...] = ()
    expires_at: str | None = None
    detail: str = ""
    kind: str = "approval"
    data: dict[str, Any] = field(default_factory=dict)

    def render_markdown(self) -> str:
        safe_scope = redact_display_text(self.scope)
        scope = f"（范围：`{safe_scope}`）" if safe_scope else ""
        lines = [f"**⚠️ 待拍板操作**{scope}"]
        lines.extend(
            f"- {redact_display_text(item)}" for item in self.items
        )
        if self.expires_at:
            lines.append(f"- 过期时间：`{self.expires_at}`")
        if self.detail and not self.items:
            lines.append(f"- 原因：{redact_display_text(self.detail)}")
        return "\n".join(lines)

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "scope": redact_display_text(self.scope),
            "items": [redact_display_text(i) for i in self.items],
            "expires_at": self.expires_at,
            "detail": redact_display_text(self.detail),
        }
        if self.kind != "approval":
            payload["kind"] = self.kind
        if self.data:
            payload["data"] = self.data
        return payload


def _format_approval_call(name: str, raw_args: str) -> str:
    try:
        parsed = json.loads(raw_args)
    except ValueError:
        parsed = None
    safe_name = redact_display_text(name)
    if name == "git_host_push" and isinstance(parsed, Mapping):
        repo = redact_display_text(str(parsed.get("repo_path", "")))[:160]
        remote = redact_display_text(str(parsed.get("remote", "origin")))[:80]
        branch = redact_display_text(str(parsed.get("branch", "HEAD")))[:80]
        return f"`git_host_push`：`{repo}` → `{remote}/{branch}`"
    summary = summarize_tool_args(safe_name, raw_args, limit=80)
    return f"`{safe_name}` {summary}".rstrip()


def _decode_call(call: Mapping[str, Any]) -> tuple[str, str, str]:
    fn = call.get("function")
    if isinstance(fn, Mapping):
        return (
            str(call.get("id") or call.get("call_id") or ""),
            str(fn.get("name", "")),
            str(fn.get("arguments", "")),
        )
    return (
        str(call.get("call_id") or call.get("id") or ""),
        str(call.get("name", "")),
        str(call.get("arguments", "")),
    )


def _extract_message_calls(
    payload: Mapping[str, Any],
) -> dict[str, tuple[str, str]]:
    msg = payload.get("message")
    if not isinstance(msg, Mapping):
        return {}
    out: dict[str, tuple[str, str]] = {}
    for call in msg.get("tool_calls") or ():
        if isinstance(call, Mapping):
            cid, name, args = _decode_call(call)
            out[cid] = (name, args)
    return out


def _result_denial(payload: Mapping[str, Any]) -> tuple[str, str]:
    msg = payload.get("message")
    if not isinstance(msg, Mapping):
        return "", ""
    text = str(msg.get("content", ""))
    if "[NEED_DECISION]" not in text:
        return "", ""
    cid = str(msg.get("tool_call_id") or payload.get("tool_call_id") or "")
    return cid, redact_display_text(text.strip().splitlines()[0])[:160]


def _collect_risky_calls(
    payload: Mapping[str, Any],
    calls_by_id: dict[str, tuple[str, str]],
    risky: list[str],
) -> None:
    for cid, (name, args) in _extract_message_calls(payload).items():
        calls_by_id[cid] = (name, args)
        if name in _HIGH_RISK_TOOLS:
            risky.append(_format_approval_call(name, args))


def _collect_denial(payload: Mapping[str, Any], matched_ids: set[str]) -> str:
    cid, denial = _result_denial(payload)
    if denial and cid:
        matched_ids.add(cid)
    return denial


def _surface_approval_items(
    events: Sequence[Any],
) -> tuple[tuple[str, ...], str]:
    calls_by_id: dict[str, tuple[str, str]] = {}
    risky: list[str] = []
    detail = ""
    matched_ids: set[str] = set()
    for ev in events:
        if ev.event_type == EventType.TOOL_CALL:
            _collect_risky_calls(ev.payload, calls_by_id, risky)
        elif ev.event_type == EventType.TOOL_RESULT:
            denial = _collect_denial(ev.payload, matched_ids)
            if denial:
                detail = denial
    items = [
        _format_approval_call(*calls_by_id[cid])
        for cid in matched_ids
        if cid in calls_by_id
    ]
    return (tuple(items) if items else tuple(risky[-3:])), detail


async def _safe_surface(
    store: Any, session_id: str
) -> tuple[tuple[str, ...], str]:
    try:
        return _surface_approval_items(await store.load_surface(session_id))
    except Exception:  # noqa: BLE001
        logger.debug("Approval surface projection unavailable", exc_info=True)
        return (), ""


async def _native_approval_items(
    store: Any, session_id: str
) -> tuple[tuple[str, ...], str | None]:
    from nextloop.events.approval import pending_approval

    try:
        req = pending_approval(await store.load_recovery(session_id))
    except Exception:  # noqa: BLE001
        logger.debug("Native approval projection unavailable", exc_info=True)
        return (), None
    if req is None:
        return (), None
    return (
        tuple(
            _format_approval_call(i.name, i.canonical_arguments)
            for i in req.items
        ),
        req.expires_at,
    )


WAITING_APPROVAL_SNAPSHOT_VERSION = 1
WAITING_APPROVAL_MAX_BYTES = 16 * 1024


def _dump_waiting_snapshot(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def encode_waiting_approval(
    brief: ApprovalBrief, *, requested_at: str
) -> str:
    """Serialize an ApprovalBrief into a bounded v1 JSON snapshot (pure)."""
    payload: dict[str, Any] = {
        "version": WAITING_APPROVAL_SNAPSHOT_VERSION,
        "requested_at": requested_at,
        "scope": redact_display_text(brief.scope),
        "items": [redact_display_text(i) for i in brief.items],
        "expires_at": brief.expires_at,
        "detail": redact_display_text(brief.detail),
        "kind": brief.kind,
        "data": dict(brief.data),
    }
    raw = _dump_waiting_snapshot(payload)
    if len(raw.encode("utf-8")) <= WAITING_APPROVAL_MAX_BYTES:
        return raw
    payload["items"] = [item[:512] for item in brief.items[:8]]
    raw = _dump_waiting_snapshot(payload)
    if len(raw.encode("utf-8")) <= WAITING_APPROVAL_MAX_BYTES:
        return raw
    payload["data"] = {}
    while payload["items"]:
        raw = _dump_waiting_snapshot(payload)
        if len(raw.encode("utf-8")) <= WAITING_APPROVAL_MAX_BYTES:
            return raw
        payload["items"] = payload["items"][:-1]
    payload["detail"] = brief.detail[:2048]
    payload["scope"] = brief.scope[:256]
    raw = _dump_waiting_snapshot(payload)
    if len(raw.encode("utf-8")) > WAITING_APPROVAL_MAX_BYTES:
        payload["detail"] = brief.detail[:512]
        raw = _dump_waiting_snapshot(payload)
    return raw


def approval_brief_from_snapshot(raw: str) -> ApprovalBrief | None:
    """Decode a persisted v1 waiting_approval snapshot; invalid -> None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    version = obj.get("version")
    if type(version) is not int or version != WAITING_APPROVAL_SNAPSHOT_VERSION:
        return None
    scope = obj.get("scope")
    items = obj.get("items")
    expires_at = obj.get("expires_at")
    detail = obj.get("detail")
    kind = obj.get("kind")
    data = obj.get("data")
    requested_at = obj.get("requested_at", "")
    if not (
        isinstance(scope, str)
        and isinstance(items, list)
        and all(isinstance(item, str) for item in items)
        and (expires_at is None or isinstance(expires_at, str))
        and isinstance(detail, str)
        and isinstance(kind, str)
        and isinstance(data, dict)
        and isinstance(requested_at, str)
    ):
        return None
    return ApprovalBrief(
        scope=scope,
        items=tuple(items),
        expires_at=expires_at,
        detail=detail,
        kind=kind,
        data=dict(data),
    )


def native_approval_expired_from_snapshot(raw: str) -> bool | None:
    """Return snapshot expiry verdict, or None to fall back to live store."""
    from datetime import UTC, datetime

    brief = approval_brief_from_snapshot(raw)
    if brief is None or not brief.expires_at:
        return None
    try:
        exp = datetime.fromisoformat(brief.expires_at)
    except ValueError:
        return None
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=UTC)
    return exp <= datetime.now(UTC)


def plan_approval_brief(
    plan: Mapping[str, Any],
    *,
    scope: str = "",
    expires_at: str | None = None,
    detail: str = "",
) -> ApprovalBrief:
    """Build the structured plan ApprovalBrief from plan fields (pure)."""
    goal = str(plan.get("goal") or "")
    sections: list[str] = []
    if plan.get("background"):
        sections.append(f"背景: {plan['background']}")
    if goal:
        sections.append(f"目标: {goal}")
    files = plan.get("files") or []
    if files:
        sections.append("涉及文件: " + ", ".join(map(str, files)))
    steps = plan.get("steps") or []
    if steps:
        sections.append(
            "实施步骤:\n"
            + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(steps))
        )
    verification = plan.get("verification") or []
    if verification:
        sections.append(
            "验证方式:\n" + "\n".join(f"- {s}" for s in verification)
        )
    risks = plan.get("risks") or []
    if risks:
        sections.append("风险:\n" + "\n".join(f"- {s}" for s in risks))
    watch = plan.get("watch")
    if isinstance(watch, dict):
        sections.append(
            "盯盘规则: 每 "
            f"{watch.get('wake_interval_sec', 0)}s 或事件触发，"
            f"停止条件 {watch.get('until', 'false')}"
        )
    return ApprovalBrief(
        scope=goal or scope,
        items=tuple(sections),
        expires_at=expires_at,
        detail=detail,
        kind="plan",
        data=dict(plan),
    )


def plan_brief_from_json(
    plan_json: str,
    *,
    scope: str = "",
    expires_at: str | None = None,
    detail: str = "",
) -> ApprovalBrief | None:
    """Parse plan_json into a plan ApprovalBrief, or None if invalid."""
    if not plan_json:
        return None
    try:
        plan = json.loads(plan_json)
    except ValueError:
        return None
    if not isinstance(plan, dict):
        return None
    return plan_approval_brief(
        plan, scope=scope, expires_at=expires_at, detail=detail
    )


def fallback_waiting_approval_snapshot(
    *,
    plan_json: str = "",
    summary: str = "",
    scope: str = "",
    requested_at: str,
) -> str:
    """Build a minimal snapshot from row-local fields only (zero store IO)."""
    plan_brief = plan_brief_from_json(plan_json, scope=scope)
    if plan_brief is not None:
        return encode_waiting_approval(
            plan_brief, requested_at=requested_at
        )
    detail = ""
    if "[NEED_DECISION]" in summary:
        idx = summary.find("[NEED_DECISION]")
        detail = redact_display_text(summary[idx:].splitlines()[0])[:160]
    brief = ApprovalBrief(scope=scope, detail=detail)
    return encode_waiting_approval(brief, requested_at=requested_at)


async def build_approval_brief(
    task: Any, store: Any = None
) -> ApprovalBrief:
    """Read persisted waiting_approval snapshot, or replay legacy rows."""
    snapshot = approval_brief_from_snapshot(
        str(getattr(task, "waiting_approval_json", "") or "")
    )
    if snapshot is not None:
        return snapshot
    sid = str(getattr(task, "session_id", "") or "")
    if store is None:
        items: tuple[str, ...] = ()
        detail = ""
        native_items: tuple[str, ...] = ()
        expires_at: str | None = None
    else:
        items, detail = await _safe_surface(store, sid)
        native_items, expires_at = await _native_approval_items(store, sid)
    scope = str(getattr(task, "pending_approval_scope", "") or "")
    plan_brief = plan_brief_from_json(
        str(getattr(task, "plan_json", "") or ""),
        scope=scope,
        expires_at=expires_at,
        detail=detail,
    )
    if plan_brief is not None:
        return plan_brief
    summary = str(getattr(task, "summary", "") or "")
    if not detail and "[NEED_DECISION]" in summary:
        idx = summary.find("[NEED_DECISION]")
        detail = redact_display_text(summary[idx:].splitlines()[0])[:160]
    return ApprovalBrief(
        scope=scope,
        items=items or native_items,
        expires_at=expires_at,
        detail=detail,
    )


@dataclass
class _BoardEntry:
    tracker: StepTracker
    label: str
    active: bool = True

    @property
    def tag(self) -> str:
        base = self.label.removesuffix(" 盲审")
        suffix = " 盲审" if self.label.endswith(" 盲审") else ""
        return f"[{specialist_label(base)}{suffix}]"


class CardStepsBoard:
    """Per-card registry so parent/child/consult steps never overwrite each other."""

    def __init__(self) -> None:
        self._entries: dict[str, _BoardEntry] = {}
        self._lock = threading.Lock()

    def register(self, key: str, tracker: StepTracker, label: str) -> None:
        with self._lock:
            self._entries[key] = _BoardEntry(tracker=tracker, label=label)

    def set_active(
        self, key: str, active: bool  # bits:allow(BCS004): state toggle
    ) -> None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                entry.active = active

    def lines(self) -> tuple[str, ...]:
        with self._lock:
            entries = list(self._entries.values())
        if not entries:
            return ()
        if len(entries) == 1:
            return entries[0].tracker.lines()
        out: list[str] = []
        for entry in entries:
            sub = entry.tracker.lines()
            if sub:
                out.extend(f"{entry.tag} {line}" for line in sub)
            elif entry.active:
                out.append(f"{entry.tag} ⏳ 启动中…")
        return tuple(out[-40:])

    def status_line(self, fallback: str = "") -> str:
        with self._lock:
            entries = [
                e for e in reversed(list(self._entries.values())) if e.active
            ]
        if not entries:
            return fallback
        return "\n".join(e.tracker.status_line(e.label) for e in entries[:2])


def _cache_pct_label(usage: Any) -> str:
    if usage is None or not usage.input_tokens:
        return ""
    if not usage.cached_input_tokens:
        return ""
    pct = round(100 * usage.cached_input_tokens / max(1, usage.input_tokens))
    return f"缓存 {pct}%"


def format_turn_telemetry(trace: TurnTrace) -> str:
    """Render compact `🐾 12.4s · 4 步 · 3 工具 · 缓存 91% · model` footer."""
    model = trace.model_calls[-1].model if trace.model_calls else None
    candidates = [
        format_duration_ms(trace.duration_ms),
        f"{trace.step_count} 步" if trace.step_count else "",
        f"{trace.tool_call_count} 工具" if trace.tool_call_count else "",
        _cache_pct_label(trace.usage),
        f"整理上下文 ×{trace.compaction_count}" if trace.compaction_count else "",
        model or "",
    ]
    parts = [p for p in candidates if p]
    return f"🐾 {' · '.join(parts)}" if parts else ""


def _calls_duration_ms(
    calls: Sequence[Any], elapsed_ms: float | None
) -> float | None:
    if elapsed_ms is not None:
        return elapsed_ms
    from datetime import datetime

    stamps = [
        datetime.fromisoformat(s).timestamp()
        for c in calls
        for s in (c.started_at, c.ended_at)
        if s
    ]
    if len(stamps) >= 2:
        return max(0.0, (max(stamps) - min(stamps)) * 1000)
    return sum(c.duration_ms or 0.0 for c in calls)


def telemetry_from_traces(
    traces: Sequence[TraceRecord], *, elapsed_ms: float | None = None
) -> str:
    """Build telemetry from TurnTrace, or synthesize from call traces."""
    from nextloop import ModelCallTrace, ModelUsage

    from nika.timing import observe_turn_traces

    observe_turn_traces(traces)

    for trace in reversed(traces):
        if isinstance(trace, TurnTrace):
            return format_turn_telemetry(trace)
    calls = [
        t
        for t in traces
        if isinstance(t, ModelCallTrace) and t.purpose == "inference"
    ]
    if not calls:
        return ""
    tools = [t for t in traces if isinstance(t, ToolCallTrace)]
    inp = sum(c.usage.input_tokens or 0 for c in calls if c.usage)
    out = sum(c.usage.output_tokens or 0 for c in calls if c.usage)
    has_cache = any(
        c.usage.cached_input_tokens is not None for c in calls if c.usage
    )
    cached = (
        sum(c.usage.cached_input_tokens or 0 for c in calls if c.usage)
        if has_cache
        else None
    )
    timing = (
        TimingSource.MEASURED
        if elapsed_ms is not None
        else TimingSource.EVENT_OBSERVED
    )
    synth = TurnTrace(
        session_id=calls[-1].session_id,
        turn=calls[-1].turn,
        status="succeeded",
        step_count=max(c.step for c in calls),
        model_call_count=len(calls),
        tool_call_count=len(tools),
        rejected_batch_count=0,
        compaction_count=0,
        usage=ModelUsage(
            input_tokens=inp, output_tokens=out, cached_input_tokens=cached
        ),
        final_content=None,
        final_message_id=None,
        error=None,
        recovered=False,
        started_at=None,
        ended_at=None,
        duration_ms=_calls_duration_ms(calls, elapsed_ms),
        timing_source=timing,
        model_calls=tuple(calls),
        tool_calls=tuple(tools),
    )
    return format_turn_telemetry(synth)


async def latest_turn_telemetry(
    store: Any, session_id: str, *, elapsed_ms: float | None = None
) -> str:
    """Project turn telemetry from full session_events, including live turns."""
    from nextloop import project_traces

    loader = getattr(store, "load_recovery", None) or store.load_surface
    try:
        traces = project_traces(await loader(session_id))
    except Exception:  # noqa: BLE001
        logger.debug("Turn telemetry unavailable", exc_info=True)
        return ""
    return telemetry_from_traces(traces, elapsed_ms=elapsed_ms)


class PreviewProgressBridge:
    def __init__(
        self,
        card: LiveStatusCardSession,
        *,
        label: str = "",
        can_finalize: Callable[[], bool] | None = None,
        store: Any | None = None,
        session_id: str = "",
    ) -> None:
        self.card = card
        self._can_finalize = can_finalize
        self._label = label
        self._store = store
        self._session_id = session_id
        self._board_key = session_id or label or "main"
        self._tracker = StepTracker(clock=card.clock)
        self.card.steps_board.register(
            self._board_key, self._tracker, label or "main"
        )
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._closed = False
        self._flushed = False
        self._futures: list[Future[str]] = []

    @property
    def tracker(self) -> StepTracker:
        return self._tracker

    def steps_lines(self) -> tuple[str, ...]:
        return self._tracker.lines()

    def can_finalize(self) -> bool:
        return self._can_finalize() if self._can_finalize is not None else True

    async def _sync_traces(self) -> None:
        if self._store is None or not self._session_id:
            return
        from nextloop import project_traces


        try:
            events = latest_turn_events(
                await self._store.load_surface(self._session_id)
            )
            self._tracker.merge_traces(project_traces(events))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Step trace projection skipped: %s", exc)

    async def _push_progress(self, *, with_traces: bool) -> str:
        if with_traces:
            await self._sync_traces()
        fallback = self._tracker.status_line(self._label)
        return await self.card.emit_progress(
            self.card.steps_board.status_line(fallback)
        )

    def publish(self, event: PreviewEvent) -> None:
        changed = self._tracker.feed(event)
        if not changed:
            return
        with_traces = (
            event.kind == PreviewKind.ATTEMPT_STARTED and event.step > 1
        )
        with self._lock:
            if self._closed:
                return
            fut = asyncio.run_coroutine_threadsafe(
                self._push_progress(with_traces=with_traces),
                self._loop,
            )
            self._futures.append(fut)

    async def flush(self) -> None:
        with self._lock:
            if self._flushed:
                return
            self._closed = True
            tracked = list(self._futures)
            self._futures.clear()
        if tracked:
            await asyncio.gather(
                *(asyncio.wrap_future(f) for f in tracked),
                return_exceptions=True,
            )
        await self._sync_traces()
        self.card.steps_board.set_active(self._board_key, False)
        await self.card.flush_progress()
        self._flushed = True
