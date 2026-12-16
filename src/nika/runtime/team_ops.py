"""Intra-card team awareness ('team_ctl') and child execution receipts.

Spec / Ownership:
- Exposes read-only 'team_ctl' (main-only) with actions 'roster' and 'inspect'
  so main can inspect fellow specialists' status, resident session turns, and
  objective tool-call telemetry on the active card/thread.
- Projects nextloop ToolCallTrace records via project_traces() to append an
  objective [execution_receipt: ...] footer to child dispatch reports.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    Event,
    EventStore,
    EventType,
    ToolCallTrace,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
    project_traces,
)

from nika.contracts import SessionIdentity, SpecialistId, TaskKind, TaskStatus
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime
from nika.formal.receipt import (
    format_receipt_line,
    load_receipt,
    resolve_receipts_dir,
)
from nika.formal.tool import default_receipts_dir
from nika.storage.db import NikaLedger, TaskRecord

from .message_context import (
    USER_STEER_PREFIX,
    QueuedMessage,
    queue_rows_to_messages,
)
from .sessions import iter_surface_messages

_TEAM_SPECIALISTS = ("coder", "doc_research", "eval", "top_talent")
_FILE_MUTATION_TOOLS = frozenset({"edit", "write"})
_IGNORED_RECEIPT_TOOLS = frozenset({"report_task"})
_WIKI_REV_RE = re.compile(r"\brev\s+([0-9a-f]{6,40})\b", re.IGNORECASE)
_NONZERO_RC_RE = re.compile(
    r"(?:exit_code|returncode|exit status)\s*[=:]\s*(-?[1-9]\d*)"
    r"|\(exit\s+(-?[1-9]\d*)\)",
    re.IGNORECASE,
)

TEAM_CTL_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "roster": ActionSpec(properties={}),
        "queue": ActionSpec(
            properties={
                "specialist": {
                    "type": "string",
                    "enum": list(_TEAM_SPECIALISTS),
                    "description": "目标分身（省略则查看全队的消息队列）",
                },
            }
        ),
        "inspect": ActionSpec(
            required=("specialist",),
            properties={
                "specialist": {
                    "type": "string",
                    "description": "目标分身（coder/doc_research/eval/top_talent）",
                },
                "last_turns": {
                    "type": "integer",
                    "description": "查看最近轮数（1-8，默认 2）",
                },
            },
        ),
    },
)

TEAM_CTL_SPEC = ToolSpec(
    name="team_ctl",
    description="查看各分身状态、消息排队列表或最近对话与工具回执",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["roster", "queue", "inspect"],
                "description": (
                    "roster 看全队状态与排队摘要，queue 看分身「忙完你的忙你的」"
                    "消息队列，inspect 读本卡指定分身最近轮次"
                ),
            },
            "specialist": {
                "type": "string",
                "enum": list(_TEAM_SPECIALISTS),
                "description": "inspect 时的目标分身",
            },
            "last_turns": {
                "type": "integer",
                "minimum": 1,
                "maximum": 8,
                "description": "inspect 返回的最近轮数（默认 2）",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)


@dataclass(frozen=True)
class TurnTelemetry:
    """Objective tool execution telemetry extracted from one EventStore turn."""

    steps: int
    tool_counts: tuple[tuple[str, int], ...]
    files_touched: tuple[str, ...]
    bash_nonzero: bool
    wiki_revs: tuple[str, ...]


def _extract_path_arg(raw_args: str) -> str:
    try:
        parsed = json.loads(raw_args)
    except ValueError:
        return ""
    if not isinstance(parsed, Mapping):
        return ""
    return str(parsed.get("path") or "").strip()


def _slice_turn_events(
    events: Sequence[Event], target_turn: int
) -> Sequence[Event]:
    """Binary-search target_turn in surface events (non-decreasing ev.turn)."""
    start = bisect_left(events, target_turn, key=lambda ev: ev.turn)
    end = bisect_right(events, target_turn, key=lambda ev: ev.turn)
    return events[start:end]


def _select_turn_traces(
    events: Sequence[Event], turn: int | None
) -> list[ToolCallTrace]:
    if not events:
        return []
    target_turn = max(ev.turn for ev in events) if turn is None else turn
    turn_events = _slice_turn_events(events, target_turn)
    return [
        tr
        for tr in project_traces(turn_events)
        if isinstance(tr, ToolCallTrace) and tr.turn == target_turn
    ]


def _append_unique(items: list[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


def _is_bash_failure(tr: ToolCallTrace) -> bool:
    if tr.name != "bash":
        return False
    return bool(tr.is_error or _NONZERO_RC_RE.search(str(tr.result or "")))


def extract_turn_telemetry(
    events: Sequence[Event], *, turn: int | None = None
) -> TurnTelemetry:
    """Summarize objective tool execution for one turn (defaults to latest)."""
    traces = _select_turn_traces(events, turn)
    counts: Counter[str] = Counter()
    steps: set[int] = set()
    files: list[str] = []
    wiki_revs: list[str] = []
    bash_nonzero = False
    for tr in traces:
        if tr.name in _IGNORED_RECEIPT_TOOLS:
            continue
        counts[tr.name] += 1
        steps.add(tr.step)
        if tr.name in _FILE_MUTATION_TOOLS:
            _append_unique(files, _extract_path_arg(tr.arguments))
        if tr.name == "wiki":
            for match in _WIKI_REV_RE.finditer(str(tr.result or "")):
                _append_unique(wiki_revs, match.group(1))
        if tr.name == "bash":
            bash_nonzero = _is_bash_failure(tr)
    return TurnTelemetry(
        steps=len(steps),
        tool_counts=tuple(counts.items()),
        files_touched=tuple(files[:5]),
        bash_nonzero=bash_nonzero,
        wiki_revs=tuple(wiki_revs[:4]),
    )


def format_execution_receipt(
    telemetry: TurnTelemetry,
    *,
    extra_wiki_revs: Sequence[str] = (),
    formal_line: str = "",
) -> str:
    """Format objective harness receipt; append `formal:` line when present."""
    tools_str = (
        ",".join(f"{name}×{cnt}" for name, cnt in telemetry.tool_counts)
        if telemetry.tool_counts
        else "none"
    )
    parts = [f"steps={telemetry.steps}", f"tools={tools_str}"]
    if telemetry.files_touched:
        parts.append(f"files={','.join(telemetry.files_touched)}")
    if telemetry.bash_nonzero:
        parts.append("bash_nonzero=true")
    revs = list(telemetry.wiki_revs)
    for raw in extra_wiki_revs:
        _append_unique(revs, str(raw).strip())
    parts.append(f"wiki_rev={','.join(revs) if revs else 'none'}")
    base = f"[execution_receipt: {' | '.join(parts)}]"
    return f"{base}\n{formal_line}" if formal_line else base


def _latest_state_check_payload(events: Sequence[Event]) -> Mapping[str, Any] | None:
    """Recover the latest `state_check` tool result from THIS turn's events."""
    latest: Mapping[str, Any] | None = None
    for tr in _select_turn_traces(events, None):
        if tr.name != "state_check" or tr.is_error or not tr.result:
            continue
        try:
            payload = json.loads(str(tr.result))
        except ValueError:
            continue
        if isinstance(payload, Mapping) and payload.get("receipt_path"):
            latest = payload
    return latest


def _formal_line_for_task(
    task_id: str,
    events: Sequence[Event],
    receipt_dirs: Sequence[Path],
) -> str:
    """Surface only receipts backed by this turn's state_check result."""
    payload = _latest_state_check_payload(events)
    if payload is None:
        return ""
    if str(payload.get("task_id") or "") != task_id:
        return "formal: receipt task_id mismatch | FAIL"
    allowed_dirs = (
        tuple(resolve_receipts_dir(d) for d in receipt_dirs)
        if receipt_dirs
        else (default_receipts_dir(),)
    )
    emitted = Path(str(payload["receipt_path"])).resolve()
    if emitted.name != f"{task_id}.json" or emitted.parent not in allowed_dirs:
        return "formal: untrusted receipt path | FAIL"
    if not emitted.is_file():
        return "formal: missing receipt file | FAIL"
    try:
        receipt = load_receipt(emitted)
    except (OSError, ValueError):
        return f"formal: unreadable receipt ({emitted.name}) | FAIL"
    if receipt is None:
        return "formal: missing receipt file | FAIL"
    if receipt.task_id != task_id or receipt.ok != bool(payload.get("ok")):
        return "formal: receipt/tool-result mismatch | FAIL"
    return format_receipt_line(receipt)


async def _load_surface_safe(store: EventStore, session_id: str) -> list[Event]:
    try:
        return list(await store.load_surface(session_id))
    except (OSError, RuntimeError, ValueError):
        return []


def _surface_event_text(ev: Event) -> str:
    if ev.event_type == EventType.INPUT_ACCEPTED:
        return str(ev.payload.get("content") or "")
    if ev.event_type == EventType.USER_MESSAGE and ev.step > 0:
        msg = ev.payload.get("message")
        if isinstance(msg, Mapping):
            return str(msg.get("content") or "")
    return ""


def _extract_user_interventions(
    prompt: str, events: Sequence[Event]
) -> list[str]:
    notes: list[str] = []
    latest_turn = max((ev.turn for ev in events), default=0)
    for line in prompt.splitlines():
        if line.startswith(USER_STEER_PREFIX):
            notes.append(line[len(USER_STEER_PREFIX) :].strip())
    for ev in _slice_turn_events(events, latest_turn):
        content = _surface_event_text(ev)
        if content.startswith(USER_STEER_PREFIX):
            note = content[len(USER_STEER_PREFIX) :].strip()
            if note and note not in notes:
                notes.append(note)
    return notes


async def format_child_report_with_receipt(
    store: EventStore,
    spec_id: SpecialistId | str,
    settled: TaskRecord | None,
    *,
    receipt_dirs: Sequence[Path] = (),
) -> Completed:
    """Build message_peer result with child report and objective receipt."""
    if settled is None or settled.status == TaskStatus.FAILED:
        raise RuntimeError(f"Dispatch to {str(spec_id)} failed")
    report = (
        settled.report_status.value
        if settled.report_status
        else settled.status.value
    )
    events = await _load_surface_safe(store, settled.session_id)
    formal_line = _formal_line_for_task(settled.task_id, events, receipt_dirs)
    receipt = format_execution_receipt(
        extract_turn_telemetry(events), formal_line=formal_line
    )
    body = settled.summary or "(empty summary)"
    text = f"[{str(spec_id)} report: {report}]\n{body}\n{receipt}"
    interventions = _extract_user_interventions(settled.prompt, events)
    if interventions:
        quoted = "；".join(f"「{n[:160]}」" for n in interventions[-3:])
        text += (
            f"\n[user_intervention: 牢大在执行期间直接插话 {len(interventions)} 次："
            f"{quoted}。以牢大最新插话为准，不得因未满足原始范围而打回或重做]"
        )
    return Completed(text)


def _require_main_caller(ident: SessionIdentity | None) -> SessionIdentity:
    if ident is None:
        raise ValueError("Unbound session identity")
    if ident.specialist != SpecialistId.MAIN or ident.kind == TaskKind.CONSULT:
        raise ValueError("Only 'main' may call team_ctl")
    return ident


def _group_turns_with_tools(
    events: Sequence[Event], *, tail: int | None = None
) -> list[tuple[int, str, str, str, str]]:
    """Group surface events into (turn, ts, user, assistant, receipt) rows."""
    users: dict[int, str] = {}
    assistants: dict[int, str] = {}
    timestamps: dict[int, str] = {}
    for turn, ts, role, content in iter_surface_messages(events):
        timestamps[turn] = ts
        text = content.strip()
        if role == "user":
            users.setdefault(turn, text)
        elif role == "assistant":
            assistants[turn] = text
    ordered = sorted(set(users) | set(assistants))
    if tail is not None:
        ordered = ordered[-max(1, tail) :]
    return [
        (
            turn,
            timestamps.get(turn, ""),
            users.get(turn, ""),
            assistants.get(turn, ""),
            format_execution_receipt(extract_turn_telemetry(events, turn=turn)),
        )
        for turn in ordered
    ]


async def _format_roster_entry(
    store: EventStore,
    spec: str,
    task: TaskRecord | None,
    queue: tuple[QueuedMessage, ...] = (),
    *,
    thread_key: str = "",
) -> list[str]:
    local_queue = [
        q for q in queue if not thread_key or q.task.thread_key == thread_key
    ]
    local_running = next(
        (q for q in local_queue if q.task.status == TaskStatus.RUNNING),
        None,
    )
    local_waiting = [
        q for q in local_queue if q.task.status == TaskStatus.QUEUED
    ]
    remote_running = [
        q
        for q in queue
        if thread_key
        and q.task.thread_key != thread_key
        and q.task.status == TaskStatus.RUNNING
    ]
    lines: list[str] = []
    if local_running is not None:
        active = task if task is not None and task.status == TaskStatus.RUNNING else local_running.task
        events = await _load_surface_safe(store, active.session_id)
        receipt = format_execution_receipt(extract_turn_telemetry(events))
        rep = active.report_status.value if active.report_status else "-"
        lines.append(
            f"- {spec}: status=running | report={rep} "
            f"| updated={active.updated_at} | {receipt}"
        )
        lines.append(
            f"  working_on: task_id={local_running.task.task_id} "
            f"| {local_running.sender}：{local_running.preview}"
        )
    elif local_waiting:
        pos = next(
            idx for idx, q in enumerate(local_queue, start=1) if q.task.status == TaskStatus.QUEUED
        )
        rank = (
            f"（本卡第 {pos} 位，前面还有 {max(0, pos - 1)} 单）"
            if pos > 1
            else "（本卡第 1 位，下一单执行）"
        )
        lines.append(f"- {spec}: status=queued {rank}")
        lines.append(f"  local_queued: task_id={local_waiting[0].task.task_id}")
    elif task is not None:
        events = await _load_surface_safe(store, task.session_id)
        receipt = format_execution_receipt(extract_turn_telemetry(events))
        rep = task.report_status.value if task.report_status else "-"
        summary = (task.summary or "").strip().replace("\n", " ")[:180]
        lines.append(
            f"- {spec}: status={task.status.value} | report={rep} "
            f"| updated={task.updated_at} | {receipt}"
        )
        if summary:
            lines.append(f"  last_summary: {summary}")
    elif remote_running:
        lines.append(
            f"- {spec}: status=idle (本卡空闲，正在并行处理其他卡 "
            f"{len(remote_running)} 单)"
        )
    else:
        lines.append(f"- {spec}: idle (尚未在本卡启动会话)")

    if remote_running:
        events = await _load_surface_safe(store, remote_running[0].task.session_id)
        receipt = format_execution_receipt(extract_turn_telemetry(events))
        lines.append(
            f"  other_cards_running: {len(remote_running)} 单并行执行中"
            f"（不阻塞本卡） | task_id={remote_running[0].task.task_id} "
            f"| {remote_running[0].sender}：{remote_running[0].preview} | {receipt}"
        )
    if local_waiting:
        lines.append(
            f"  queue: 本卡排队 {len(local_waiting)} 条"
            f"（下一条 task_id={local_waiting[0].task.task_id} "
            f"来自 {local_waiting[0].sender}）"
        )
    return lines


async def _handle_roster(
    ledger: NikaLedger,
    store: EventStore,
    thread_key: str,
    specialists: Sequence[str],
) -> Completed:
    thread = await ledger.get_thread(thread_key)
    focus = thread.focus_specialist if thread is not None else "main"
    agents = await ledger.get_card_agents(thread_key)
    by_spec = {
        str(task.specialist): task
        for task in agents
        if task.specialist != SpecialistId.MAIN
    }
    lines: list[str] = [f"Card focus: {focus}"]
    snapshots = await ledger.list_team_queue_snapshots(specialists, limit=32)
    for spec in specialists:
        queue = queue_rows_to_messages(snapshots.get(spec, ()))
        lines.extend(
            await _format_roster_entry(
                store, spec, by_spec.get(spec), queue, thread_key=thread_key
            )
        )
    return Completed("\n".join(lines))


async def _handle_queue(
    ledger: NikaLedger,
    specialist: str = "",
    *,
    thread_key: str = "",
    specialists: Sequence[str] = _TEAM_SPECIALISTS,
) -> Completed:
    cleaned = specialist.strip()
    known = tuple(specialists)
    specs = (cleaned,) if cleaned in known else known
    snapshots = await ledger.list_team_queue_snapshots(
        specs, thread_key=thread_key or None
    )
    blocks: list[str] = []
    for spec in specs:
        queue = queue_rows_to_messages(snapshots.get(spec, ()))
        if not queue:
            blocks.append(
                f"[{spec} 消息队列] 本卡当前空闲，没有执行中或排队消息。"
            )
            continue
        running_cnt = sum(
            1 for q in queue if q.task.status == TaskStatus.RUNNING
        )
        waiting_cnt = len(queue) - running_cnt
        rows = [
            f"[{spec} 消息队列：{running_cnt} 条执行中，{waiting_cnt} 条等待中]"
        ]
        for item in queue:
            state = (
                "执行中"
                if item.task.status == TaskStatus.RUNNING
                else "等待中"
            )
            rows.append(
                f"- #{item.position} [{state}] task_id={item.task.task_id} "
                f"| {item.sender}：{item.preview}"
            )
        blocks.append("\n".join(rows))
    return Completed("\n\n".join(blocks))


async def _handle_inspect(
    ledger: NikaLedger,
    store: EventStore,
    *,
    thread_key: str,
    specialist: str,
    last_turns: int,
    specialists: Sequence[str],
) -> Completed:
    cleaned = specialist.strip()
    if cleaned not in specialists:
        raise ValueError(f"Unsupported specialist '{cleaned}'")
    resident = await ledger.get_latest_card_agent(thread_key, cleaned)
    if resident is None:
        return Completed(f"当前卡片上 `{cleaned}` 尚未启动过会话。")
    events = await _load_surface_safe(store, resident.session_id)
    rows = _group_turns_with_tools(events, tail=last_turns)
    rep = resident.report_status.value if resident.report_status else "-"
    header = (
        f"[{cleaned} | status={resident.status.value} | report={rep} "
        f"| session={resident.session_id}]"
    )
    if not rows:
        fallback = (resident.summary or "(无记录)").strip()
        return Completed(f"{header}\nlast_summary: {fallback}")
    blocks = [header]
    for turn, ts, user_txt, asst_txt, receipt in rows:
        blocks.append(
            f"[Turn {turn} @ {ts}]\n"
            f"Prompt: {user_txt[:400]}\n"
            f"Reply: {asst_txt[:500]}\n"
            f"{receipt}"
        )
    return Completed("\n\n".join(blocks))


def _team_ctl_schema(
    specialists: Sequence[str],
) -> tuple[ToolSpec, ActionSchema]:
    from .orchestration import with_specialist_enum

    names = list(specialists) or list(_TEAM_SPECIALISTS)
    spec = with_specialist_enum(TEAM_CTL_SPEC, names)
    actions = dict(TEAM_CTL_ACTION_SCHEMA.actions)
    queue_spec = actions["queue"]
    q_props = dict(queue_spec.properties)
    q_props["specialist"] = {**q_props["specialist"], "enum": names}
    actions["queue"] = replace(queue_spec, properties=q_props)
    actions["inspect"] = replace(
        actions["inspect"],
        properties={
            **actions["inspect"].properties,
            "specialist": {
                "type": "string",
                "description": f"目标分身（{'/'.join(names)}）",
            },
        },
    )
    return spec, ActionSchema(field="action", actions=actions)


def register_team_ops(
    runtime: NikaToolRuntime,
    ledger: NikaLedger,
    store: EventStore,
    *,
    specialists: Sequence[str] | None = None,
) -> None:
    """Register read-only 'team_ctl' onto runtime for main."""
    if "team_ctl" in {spec.name for spec in runtime.catalog()}:
        return
    known = list(specialists) if specialists else list(_TEAM_SPECIALISTS)

    async def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        ident = _require_main_caller(runtime.get_identity(ctx.session_id))
        parent = await ledger.get_task(ident.task_id)
        if parent is None:
            raise LookupError("Parent task not found")
        action = str(args["action"])
        if action == "roster":
            return await _handle_roster(
                ledger, store, parent.thread_key, known
            )
        if action == "queue":
            return await _handle_queue(
                ledger,
                specialist=str(args.get("specialist", "")),
                thread_key=parent.thread_key,
                specialists=known,
            )
        return await _handle_inspect(
            ledger,
            store,
            thread_key=parent.thread_key,
            specialist=str(args.get("specialist", "")),
            last_turns=int(args.get("last_turns", 2)),
            specialists=known,
        )

    spec, actions = _team_ctl_schema(known)
    runtime.register(
        spec,
        _handle,
        roles=["main"],
        actions=actions,
    )
