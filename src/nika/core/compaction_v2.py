"""Compaction v2: deterministic index, unfolded projection, gate, and fallback.

Spec / Ownership:
- Deterministic pre/post processing for compaction (`NIKA_COMPACTION_PROFILE=v2`):
  unfolds tool outputs in the compaction projection only, strips tool schemas,
  injects a numbered prior ledger plus still-open peer/background handles, and
  validates model output before any event is committed.
- LLM owns semantics; this module owns structure, hard gates, telemetry, and a
  non-destructive deterministic fallback snapshot.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from nextloop import (
    CandidateRequest,
    Event,
    EventType,
    FinishReason,
    HarnessError,
    LoopConfig,
    Message,
    ModelProvider,
    ModelResponse,
    ModelUsage,
    NewEvent,
    SurfaceOp,
)
from nextloop.contracts import merge_parameters
from nextloop.events.project import (
    make_compaction_request,
    project_events,
)
from nextloop.execute.model import ModelCaller

from nika.core.request_scope import compaction_request_scope

logger = logging.getLogger(__name__)

COMPACTION_PROFILE_ENV = "NIKA_COMPACTION_PROFILE"
COMPACTION_V2_PROFILE = "v2"
COMPACTION_V2_MAX_TOKENS = 16_384
COMPACTION_V2_RETRY_MAX_TOKENS = 32_768
EMPTY_LEDGER_SENTINEL = "- (none)"
# Recent auto-compaction gate/usage telemetry (bounded, in-memory).
AUTO_COMPACTION_TELEMETRY: deque[dict[str, Any]] = deque(maxlen=64)


_OPEN_HANDLES_MARKER_RE = re.compile(
    r"<!--\s*open_handles:\s*(\{[^\n]*\})\s*-->"
)



AliveTaskFilter = Callable[[Sequence[str]], Awaitable[set[str]]]

_SUMMARY_HANDLE_TERMINAL_RE = re.compile(
    r"(?<!未)停止|(?<!未)取消|已失败|(?<!未)中断|已回包|回包完成|已结束|已终止|已退出|(?<!未)关闭"
    r"|stopped|cancelled|failed|interrupted|exited|killed|closed",
    re.I,
)


def prune_terminal_handles(handles: ActiveHandles, summary: str) -> ActiveHandles:
    """Do not carry handles into the next epoch once the summary marks them terminal."""
    if not summary:
        return handles

    def _alive(hid: str) -> bool:
        for m in re.finditer(re.escape(hid), summary):
            c_lo = m.start()
            while c_lo > 0 and not _CLAUSE_BOUNDARY_RE.match(summary[c_lo - 1]):
                c_lo -= 1
            c_hi = m.end()
            while c_hi < len(summary) and not _CLAUSE_BOUNDARY_RE.match(summary[c_hi]):
                c_hi += 1
            clause = summary[c_lo:c_hi]
            if _SUMMARY_HANDLE_TERMINAL_RE.search(clause) and not _HANDLE_OPEN_OVERRIDE_RE.search(clause):
                return False
        return True

    return replace(
        handles,
        task_ids=tuple(t for t in handles.task_ids if _alive(t)),
        job_ids=tuple(j for j in handles.job_ids if _alive(j)),
    )


async def _filter_alive_handles(
    index: CompactionIndex, alive_task_ids: AliveTaskFilter | None
) -> CompactionIndex:
    if alive_task_ids is None or not index.handles.task_ids:
        return index
    try:
        alive = await alive_task_ids(index.handles.task_ids)
    except Exception:  # noqa: BLE001 - ledger lookup must never break compaction
        return index
    kept = tuple(t for t in index.handles.task_ids if t in alive)
    if kept == index.handles.task_ids:
        return index
    # Re-render context_block alongside handles so the injected prompt never
    # asks the model to list terminal task_ids that the gate no longer expects.
    # Preserve numbered_prior_ledger/prior_entries verbatim (no re-numbering).
    return _format_compaction_index(
        replace(index.handles, task_ids=kept),
        index.numbered_prior_ledger,
        index.prior_entries,
    )


def encode_open_handles_marker(handles: ActiveHandles) -> str:
    payload = {
        "task_ids": list(handles.task_ids),
        "job_ids": list(handles.job_ids),
    }
    return f"<!-- open_handles: {json.dumps(payload, ensure_ascii=False)} -->"


def _decode_open_handles_marker(text: str) -> dict[str, list[str]] | None:
    matches = list(_OPEN_HANDLES_MARKER_RE.finditer(text))
    if not matches:
        return None
    try:
        obj = json.loads(matches[-1].group(1))
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    tids = [str(t) for t in obj.get("task_ids") or [] if isinstance(t, str)]
    jids = [str(j) for j in obj.get("job_ids") or [] if isinstance(j, str)]
    return {"task_ids": tids, "job_ids": jids}



def resolve_compaction_profile(raw: str | None = None) -> str:
    """Normalize `NIKA_COMPACTION_PROFILE` to `improved` (v1), `v2`, or `legacy`."""
    value = (
        os.environ.get(COMPACTION_PROFILE_ENV, "improved") if raw is None else raw
    ).strip().lower()
    if value in ("", "improved", "v1"):
        return "improved"
    if value in (COMPACTION_V2_PROFILE, "legacy"):
        return value
    raise HarnessError(
        f"{COMPACTION_PROFILE_ENV} must be 'improved', 'v2', or 'legacy'"
    )

COMPACTION_V2_SYSTEM_PROMPT = """你负责将当前会话压缩为供后续轮次直接接续的上下文。只依据对话与下方确定性索引中已发生的事实，不编造 SHA、路径、测试结果，不复制明文密钥或 Token。严禁调用任何工具（包括 read_tool_result），直接输出纯文本。

严格按以下两个标题顺序输出（保留英文方括号标题，正文用简洁中文短句）：

[Constraint ledger]
「当前生效约束台账」：只收**当前仍生效的持久约束、安全红线、禁令与当前任务的验收口径**。
- 每条以稳定编号开头，格式为 `- [C001] 约束内容`。下方注入的旧台账已带编号：仍对当前任务生效的条目保留原编号与原意（可补充精确路径），不得静默弱化。
- **已完成的一次性子任务要求、历史交付物/旧 PR 专属的验收标准直接移出台账**，完成结果记入 `[Task summary]` 进展即可，不要把已完成事项留在台账里当墓碑，也不要让旧任务的验收口径与当前任务混杂。
- 只有「此前明文生效的禁令/授权限制，现已被用户解除或被新任务取代」（如旧工作树仅限目录禁令）才保留一行极简 `- [C001] REVOKED (<15字原因>)`，例如 `- [C001] REVOKED (旧工作树任务已交付)`。
- 台账条目里**严禁**混入 PR 进度、commit SHA、一次性测试注记、考场座位、易变表达偏好或长篇撤销理由；安全红线（如不泄露密钥、未经批准不删库/强推）保持生效。
- 若确实没有任何仍生效的持久约束与禁令，在标题下只写一行 `- (none)`。

[Task summary]
「任务状态快照」：
1. 当前目标与范围：写明当前活跃工作目录/worktree 绝对路径、当前分支与相关 PR 号，以及当前任务的验收口径。
2. 已验证进展与关键坐标：已完成的历史任务/PR 结论、commit、测试命令与退出码、关键文件路径。
3. 活跃外部句柄与待决事项：逐条列出下方索引中仍未闭合的 `task_id` / `job_id`（含一句该句柄在做什么、当前状态与下一步是等回包还是收割）；已回包或已取消的句柄不要列为在途。
4. 下一步动作与按需恢复入口：重要工具输出保留 event_id（后续轮次可用 read_tool_result 取回原文），关键产物写明文件路径。"""

_LEDGER_HEADING_RE = re.compile(r"^[ \t]*\[Constraint ledger\][ \t]*$", re.I | re.M)
_SUMMARY_HEADING_RE = re.compile(r"^[ \t]*\[Task summary\][ \t]*$", re.I | re.M)
_CID_RE = re.compile(r"\[C(\d{1,5})\]")
_REVOKED_RE = re.compile(r"\[?REVOKED\]?", re.I)
_NONE_LEDGER_RE = re.compile(r"^(?:[-*•]\s*)?(?:\((?:none|empty)\)|none|无|暂无|N/?A)[.。]?\s*$", re.I)

_ASYNC_TASK_OPEN_RES = (
    re.compile(r"\[queued task_id=([A-Za-z0-9_-]+)"),
    re.compile(
        r"\[execution_receipt: task_id=([A-Za-z0-9_-]+)[^\]]*?"
        r"(?:async_wait=true|status=(?:queued|running_async|queued_async))"
    ),
)
_ASYNC_TASK_CLOSE_RES = (
    re.compile(r"\[cancelled task_id=([A-Za-z0-9_-]+)"),
    re.compile(r"\[异步回包\s*\|\s*peer_reply_([A-Za-z0-9_-]+)[\]\s|]"),
    re.compile(
        r"task_id=([A-Za-z0-9_-]+)\s*(?:已完成|已回包|异常中断|已取消|completed)"
    ),
)
_JOB_OPEN_RE = re.compile(r"\bjob_id=([A-Za-z0-9_-]+)")
_JOB_JSON_RE = re.compile(r'"job_id"\s*:\s*"([A-Za-z0-9_-]+)"')
_TERMINAL_JOB_STATUSES = frozenset(
    {"exited", "killed", "timeout", "completed", "failed", "lost"}
)
_CMD_BRANCH_RES = (
    re.compile(
        r"\bworktree\s+add\s+(?:[^\n;]*?\s)?-b\s+([A-Za-z0-9_][A-Za-z0-9_./-]*)"
    ),
    re.compile(
        r"\bgit\s+(?:checkout|switch)\s+-[bc]\s+([A-Za-z0-9_][A-Za-z0-9_./-]*)"
    ),
    re.compile(
        r"\bgit\s+(?:checkout|switch)\s+(?!--?)([A-Za-z0-9_]+/[A-Za-z0-9_./-]*)"
    ),
)
_TEXT_BRANCH_RE = re.compile(
    r"(?:当前分支|分支|branch)\s*[:：]\s*[`'\"]*([A-Za-z0-9_]+/[A-Za-z0-9_./-]+)"
)
_PR_RES = (
    re.compile(r"/pull/(\d+)\b"),
    re.compile(r"\bPR\s*#?(\d+)\b", re.I),
)


def compaction_v2_parameters(
    *, max_tokens: int = COMPACTION_V2_MAX_TOKENS
) -> dict[str, Any]:
    """Explicit wire parameters for v2 compaction calls."""
    return {
        "max_tokens": max_tokens,
        "thinking": {"type": "disabled"},
        "reasoning_effort": "low",
    }


@dataclass(frozen=True)
class LedgerEntry:
    cid: str
    text: str
    revoked: bool


@dataclass(frozen=True)
class ActiveHandles:
    task_ids: tuple[str, ...] = ()
    job_ids: tuple[str, ...] = ()
    workdirs: tuple[str, ...] = ()
    branches: tuple[str, ...] = ()
    prs: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompactionIndex:
    numbered_prior_ledger: str
    prior_entries: tuple[LedgerEntry, ...]
    handles: ActiveHandles
    context_block: str


@dataclass(frozen=True)
class ParsedCompaction:
    summary: str
    ledger: str
    has_ledger_header: bool
    has_summary_header: bool
    ledger_explicitly_empty: bool


@dataclass(frozen=True)
class CompactionGateReport:
    ok: bool
    issues: tuple[str, ...]
    retry_hint: str
    parsed: ParsedCompaction
    ledger_coverage: float
    handle_recall: float
    missing_handles: tuple[str, ...] = ()
    missing_ledger_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompactionRunResult:
    ok: bool
    summary: str
    ledger: str
    raw_output: str
    finish_reason: str
    usage: dict[str, int]
    duration_ms: float
    retry_count: int
    pre_tokens: int
    ledger_item_count: int
    prev_compaction_seq: int | None
    gate: CompactionGateReport
    index: CompactionIndex
    request: CandidateRequest
    attempt_events: tuple[NewEvent, ...] = ()
    error: str | None = None


def _is_none_ledger_body(body: str) -> bool:
    """True only for an explicit `(none)`/`无` marker, never for a blank section."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return False
    return all(_NONE_LEDGER_RE.match(line) is not None for line in lines)


def _is_revoked_text(text: str) -> bool:
    return _REVOKED_RE.search(text) is not None


def number_ledger(
    prior_ledger: str | None,
) -> tuple[str, tuple[LedgerEntry, ...]]:
    """Assign stable `[Cxxx]` IDs to prior ledger lines, preserving existing IDs."""
    if not prior_ledger or not prior_ledger.strip():
        return "", ()
    raw_lines = [
        line.strip()
        for line in prior_ledger.splitlines()
        if line.strip() and _NONE_LEDGER_RE.match(line.strip()) is None
    ]
    if not raw_lines:
        return "", ()
    used_nums: set[int] = set()
    for line in raw_lines:
        match = _CID_RE.search(line)
        if match is not None:
            used_nums.add(int(match.group(1)))
    next_num = 1
    numbered: list[str] = []
    entries: list[LedgerEntry] = []
    for line in raw_lines:
        bullet = ""
        body = line
        bullet_match = re.match(r"^([-*•]\s+|\d+\.\s+)(.*)$", line)
        if bullet_match is not None:
            bullet = "- "
            body = bullet_match.group(2).strip()
        match = _CID_RE.search(body)
        if match is not None:
            cid = f"[C{int(match.group(1)):03d}]"
            numbered_line = f"{bullet}{body}"
        else:
            while next_num in used_nums:
                next_num += 1
            used_nums.add(next_num)
            cid = f"[C{next_num:03d}]"
            numbered_line = f"- {cid} {body}"
            next_num += 1
        numbered.append(numbered_line)
        entries.append(
            LedgerEntry(cid=cid, text=body, revoked=_is_revoked_text(body))
        )
    return "\n".join(numbered), tuple(entries)


def _message_payload(event: Event) -> Mapping[str, Any]:
    msg = event.payload.get("message")
    if isinstance(msg, Mapping):
        return msg
    return event.payload


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(str(block["text"]))
        return "\n".join(parts)
    return ""


def _event_text(event: Event) -> str:
    if event.event_type == EventType.INPUT_ACCEPTED:
        for key in ("content", "prompt", "text", "message"):
            val = event.payload.get(key)
            if isinstance(val, str) and val:
                return val
    msg = _message_payload(event)
    return _content_text(msg.get("content"))


def _iter_tool_calls(event: Event) -> list[tuple[str, str, dict[str, Any]]]:
    if event.event_type not in (EventType.ASSISTANT_MESSAGE, EventType.TOOL_CALL):
        return []
    msg = _message_payload(event)
    raw_calls = msg.get("tool_calls")
    calls: list[tuple[str, str, dict[str, Any]]] = []
    if isinstance(raw_calls, list):
        for item in raw_calls:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "")
            call_id = str(item.get("call_id") or "")
            args = _parse_json_args(item.get("arguments"))
            calls.append((call_id, name, args))
    elif event.event_type == EventType.TOOL_CALL:
        name = str(event.payload.get("name") or "")
        call_id = str(event.payload.get("call_id") or "")
        calls.append(
            (call_id, name, _parse_json_args(event.payload.get("arguments")))
        )
    return calls


def _parse_json_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _append_unique(items: list[str], seen: set[str], value: str) -> None:
    cleaned = value.strip().rstrip("`'\"，。；、）)")
    if cleaned and cleaned not in seen:
        seen.add(cleaned)
        items.append(cleaned)


class _HandleScanner:
    """Shared state machine for open peer tasks, detached jobs, and coords."""

    def __init__(self) -> None:
        self.open_tasks: dict[str, int] = {}
        self.closed_tasks: set[str] = set()
        self.open_jobs: dict[str, int] = {}
        self.closed_jobs: set[str] = set()
        self.call_names: dict[str, tuple[str, dict[str, Any]]] = {}
        self.workdirs: list[str] = []
        self.seen_dirs: set[str] = set()
        self.branches: list[str] = []
        self.seen_branches: set[str] = set()
        self.prs: list[str] = []
        self.seen_prs: set[str] = set()

    def scan_tool_call(
        self, call_id: str, name: str, args: Mapping[str, Any]
    ) -> None:
        if call_id:
            self.call_names[call_id] = (name, dict(args))
        if name == "message_peer":
            cancel_id = str(args.get("cancel_task_id") or "").strip()
            if cancel_id:
                self.closed_tasks.add(cancel_id)
        cwd = args.get("cwd")
        if isinstance(cwd, str) and cwd.startswith("/"):
            _append_unique(self.workdirs, self.seen_dirs, cwd)
        cmd = args.get("command")
        if isinstance(cmd, str):
            for regex in _CMD_BRANCH_RES:
                for m in regex.finditer(cmd):
                    _append_unique(self.branches, self.seen_branches, m.group(1))
            for m in re.finditer(r"(?:^|\s)cd\s+(/[^\s;&|]+)", cmd):
                _append_unique(self.workdirs, self.seen_dirs, m.group(1))
            for m in re.finditer(
                r"\bworktree\s+add\s+[^\n;]*?(/[^\s;&|]+)", cmd
            ):
                _append_unique(self.workdirs, self.seen_dirs, m.group(1))

    def scan_tool_result(
        self,
        call_id: str,
        fallback_name: str,
        text: str,
        seq: int,
        *,
        is_error: bool = False,
    ) -> None:
        name, args = self.call_names.get(call_id, (fallback_name, {}))
        if name == "message_peer":
            stripped = text.lstrip()
            if stripped.startswith("[queued task_id="):
                m = _ASYNC_TASK_OPEN_RES[0].search(stripped.splitlines()[0])
                if m:
                    self.open_tasks[m.group(1)] = seq
            # Only the outer trailing execution_receipt belongs to THIS session;
            # a sync reply body may quote child-session dispatch receipts.
            last_receipt = text.rfind("[execution_receipt:")
            if last_receipt >= 0:
                tail = text[last_receipt:].splitlines()[0]
                spec = str(args.get("specialist") or "").strip()
                if not spec or f"specialist={spec}" in tail:
                    m = _ASYNC_TASK_OPEN_RES[1].search(tail)
                    if m:
                        self.open_tasks[m.group(1)] = seq
            self.scan_close_markers(text, machine_only=True)

        if name == "job_ctl":
            jid = str(args.get("job_id") or "").strip()
            action = str(args.get("action") or "").strip()
            if jid and action == "kill" and not is_error:
                self.closed_jobs.add(jid)
            elif jid and action == "status":
                parsed = _parse_json_args(text)
                status = str(parsed.get("status") or "").lower()
                err = str(parsed.get("error") or "").lower()
                missing = "not found" in err or (
                    not parsed
                    and len(text.strip()) < 160
                    and "not found" in text.lower()
                )
                if is_error or missing or status in _TERMINAL_JOB_STATUSES:
                    self.closed_jobs.add(jid)

        job_matches = [m.group(1) for m in _JOB_OPEN_RE.finditer(text)]
        if not job_matches:
            job_matches = [m.group(1) for m in _JOB_JSON_RE.finditer(text)]
        elif name == "bash":
            detached = args.get("detach") is True or (
                str(args.get("detach") or "").strip().lower() == "true"
            )
            looks_like_detach_receipt = "Use job_ctl" in text and (
                "status=running" in text or "status=starting" in text
            )
            if (detached or not args) and looks_like_detach_receipt:
                for jid in job_matches:
                    if jid not in self.open_jobs:
                        self.open_jobs[jid] = seq

    def scan_close_markers(self, text: str, *, machine_only: bool = False) -> None:
        regexes = _ASYNC_TASK_CLOSE_RES[:2] if machine_only else _ASYNC_TASK_CLOSE_RES
        for regex in regexes:
            for m in regex.finditer(text):
                self.closed_tasks.add(m.group(1))

    def scan_user_text(self, text: str) -> None:
        self.scan_close_markers(text)
        for m in _PR_RES[0].finditer(text):
            _append_unique(self.prs, self.seen_prs, m.group(1))
        for m in _PR_RES[1].finditer(text):
            _append_unique(self.prs, self.seen_prs, m.group(1))
        for m in _TEXT_BRANCH_RE.finditer(text):
            _append_unique(self.branches, self.seen_branches, m.group(1))

    def finish(self) -> ActiveHandles:
        workdirs = list(self.workdirs)
        if workdirs:
            latest = workdirs.pop()
            workdirs.insert(0, latest)
        return ActiveHandles(
            task_ids=tuple(t for t in self.open_tasks if t not in self.closed_tasks),
            job_ids=tuple(j for j in self.open_jobs if j not in self.closed_jobs),
            workdirs=(
                tuple(workdirs[-4:])
                if len(workdirs) <= 4
                else (workdirs[0], *workdirs[-3:])
            ),
            branches=tuple(self.branches[-4:]),
            prs=tuple(self.prs[-4:]),
        )



_HANDLE_CARRY_TASK_RE = re.compile(r"\btask_[A-Za-z0-9_-]{8,}\b")
_HANDLE_CARRY_JOB_RE = re.compile(r"\bjob_[A-Za-z0-9_-]{4,}\b")
_HANDLE_CLOSED_WORD_RE = re.compile(
    r"已回包|回包完成|已取消|已结束|已退出|已终止|(?<!未)关闭|exited|killed|cancelled|closed",
    re.I,
)
_HANDLE_OPEN_OVERRIDE_RE = re.compile(
    r"等待回包|等回包|等[^，。；;\n]{0,64}回包|待[^，。；;\n]{0,64}(?:回包|完成后|结束后)"
    r"|等待结果|等待验收|在途|运行中|评审中|未闭合|queued|running|waiting",
    re.I,
)
_HANDLE_OPEN_LINE_RE = re.compile(
    r"在途|等待|等回包|运行中|评审中|未闭合|queued|running", re.I
)


_CLAUSE_BOUNDARY_RE = re.compile(r"[；;。\n（）()]")
_PROGRESS_SECTION_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|\*{1,2}\s*)?(?:[-*]\s*)?2[.、)]\s*\S"
)
_NUMBERED_SECTION_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|\*{1,2}\s*)?(?:[-*]\s*)?[1345][.、)]\s*\S"
)
_FUTURE_COND_PREFIX_RE = re.compile(r"(?:^|[\s:：*\-，,])(?:待|等|如果|若)\s*$")


def _handle_clause_is_open(clause: str, before_id: str, *, in_progress: bool) -> bool:
    has_open = bool(_HANDLE_OPEN_OVERRIDE_RE.search(clause))
    has_terminal = bool(_HANDLE_CLOSED_WORD_RE.search(clause))
    has_partial = "已完成" in clause or "已合并" in clause or "已合入" in clause
    conditional = bool(_FUTURE_COND_PREFIX_RE.search(before_id))
    if in_progress:
        return has_open and not (has_terminal or has_partial)
    if has_terminal and not conditional:
        return False
    # Without an explicit machine marker, only carry handles whose clause
    # explicitly marks them as still open/waiting.
    return has_open


def _seed_handles_from_compaction(
    scanner: _HandleScanner, payload: Mapping[str, Any], seq: int
) -> None:
    """Carry still-open handles across an epoch boundary before scanning new events."""
    summary = str(payload.get("summary") or "")
    scanner.scan_close_markers(summary, machine_only=True)
    raw = payload.get("open_handles")
    if not isinstance(raw, Mapping):
        raw = _decode_open_handles_marker(summary)
    seeded = False
    if isinstance(raw, Mapping):
        tids = raw.get("task_ids")
        jids = raw.get("job_ids")
        if isinstance(tids, list) or isinstance(jids, list):
            seeded = True
            for tid in tids if isinstance(tids, list) else ():
                if isinstance(tid, str) and tid:
                    scanner.open_tasks.setdefault(tid, seq)
            for jid in jids if isinstance(jids, list) else ():
                if isinstance(jid, str) and jid:
                    scanner.open_jobs.setdefault(jid, seq)
    if not seeded and summary:
        in_progress = False
        spans: list[tuple[int, bool]] = []
        pos = 0
        for ln in summary.splitlines(keepends=True):
            if _PROGRESS_SECTION_RE.match(ln):
                in_progress = True
            elif _NUMBERED_SECTION_RE.match(ln):
                in_progress = False
            spans.append((pos, in_progress))
            pos += len(ln)

        def _is_progress_at(offset: int) -> bool:
            flag = False
            for start_off, flag in spans:
                if start_off > offset:
                    break
                in_prog = flag
            return in_prog

        for regex, target in (
            (_HANDLE_CARRY_TASK_RE, scanner.open_tasks),
            (_HANDLE_CARRY_JOB_RE, scanner.open_jobs),
        ):
            for m in regex.finditer(summary):
                c_lo = m.start()
                while c_lo > 0 and not _CLAUSE_BOUNDARY_RE.match(summary[c_lo - 1]):
                    c_lo -= 1
                c_hi = m.end()
                while c_hi < len(summary) and not _CLAUSE_BOUNDARY_RE.match(
                    summary[c_hi]
                ):
                    c_hi += 1
                # Include a role tag immediately following the ID, e.g. task_x（coder）：...
                if c_hi < len(summary) and summary[c_hi] in "（(":
                    close_ch = "）" if summary[c_hi] == "（" else ")"
                    close_pos = summary.find(close_ch, c_hi + 1)
                    if close_pos >= 0 and close_pos - c_hi <= 24:
                        c_hi = close_pos + 1
                        while c_hi < len(summary) and not _CLAUSE_BOUNDARY_RE.match(
                            summary[c_hi]
                        ):
                            c_hi += 1
                # Include an immediately following comma-clause that states wait status.
                cont = re.match(r"^[，,]\s*(?:在途|等待|等回包)[^；;。\n]{0,32}", summary[c_hi:])
                if cont:
                    c_hi += cont.end()
                clause = summary[c_lo:c_hi]
                before_id = summary[c_lo : m.start()]
                if _handle_clause_is_open(
                    clause, before_id, in_progress=_is_progress_at(m.start())
                ):
                    target.setdefault(m.group(0), seq)


def extract_active_handles(events: Sequence[Event]) -> ActiveHandles:
    """Scan events for still-open peer `task_id`s, detached `job_id`s, and coords."""
    scanner = _HandleScanner()
    start = 0
    for idx in range(len(events) - 1, -1, -1):
        if events[idx].event_type == EventType.COMPACTION:
            _seed_handles_from_compaction(scanner, events[idx].payload, events[idx].seq)
            start = idx + 1
            break
    for event in events[start:]:
        for call_id, name, args in _iter_tool_calls(event):
            scanner.scan_tool_call(call_id, name, args)
        if event.event_type == EventType.TOOL_RESULT:
            msg = _message_payload(event)
            call_id = str(
                msg.get("tool_call_id") or event.payload.get("tool_call_id") or ""
            )
            name = str(msg.get("name") or event.payload.get("name") or "")
            scanner.scan_tool_result(
                call_id,
                name,
                _event_text(event),
                event.seq,
                is_error=(
                    bool(outcome.get("is_error"))
                    if isinstance(
                        (outcome := event.payload.get("outcome")), Mapping
                    )
                    else bool(event.payload.get("is_error"))
                ),
            )
        elif event.event_type in (
            EventType.USER_MESSAGE,
            EventType.INPUT_ACCEPTED,
            EventType.RECONCILIATION_RESULT,
        ):
            scanner.scan_user_text(_event_text(event))
    return scanner.finish()


def extract_handles_from_messages(messages: Sequence[Message]) -> ActiveHandles:
    """Scan projected `Message`s (used by the auto-compaction provider wrapper)."""
    scanner = _HandleScanner()
    start_idx = 0
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        content = msg.content.lstrip() if msg.role == "user" else ""
        if content.startswith("[Constraint ledger]") and "\n\n[Task summary]\n" in content:
            parsed = parse_compaction_output_v2(content)
            _seed_handles_from_compaction(scanner, {"summary": parsed.summary}, idx + 1)
            start_idx = idx + 1
            break
    for seq, msg in enumerate(messages[start_idx:], start=start_idx + 1):
        if msg.role == "assistant":
            for call in msg.tool_calls:
                scanner.scan_tool_call(
                    call.call_id, call.name, _parse_json_args(call.arguments)
                )
        elif msg.role == "tool":
            text = _content_text(msg.content)
            scanner.scan_tool_result(
                msg.tool_call_id or "",
                msg.name or "",
                text,
                seq,
                is_error=text.lstrip().lower().startswith("[tool error]"),
            )
        elif msg.role == "user":
            scanner.scan_user_text(_content_text(msg.content))
    return scanner.finish()


def extract_prior_ledger_from_messages(messages: Sequence[Message]) -> str:
    """Recover the prior ledger embedded by nextloop's compaction prompt/surface."""
    if not messages:
        return ""
    last = messages[-1].content
    marker = "Existing constraint ledger"
    pos = last.rfind(marker)
    if pos >= 0:
        tail = last[pos:]
        _, sep, block = tail.partition("[Constraint ledger]")
        if sep:
            body = block.strip()
            return "" if _is_none_ledger_body(body) else body
    for msg in reversed(messages[:-1]):
        # Only match nextloop's projected compaction envelope
        # (`[Constraint ledger]\n...\n\n[Task summary]\n...`), never a user
        # message quoting or discussing the heading format.
        if msg.role != "user":
            continue
        content = msg.content.lstrip()
        if not (
            content.startswith("[Constraint ledger]")
            and "\n\n[Task summary]\n" in content
        ):
            continue
        parsed = parse_compaction_output_v2(content)
        if parsed.has_ledger_header:
            return "" if parsed.ledger_explicitly_empty else parsed.ledger
    return ""


def _format_compaction_index(
    handles: ActiveHandles,
    numbered: str,
    entries: tuple[LedgerEntry, ...],
) -> CompactionIndex:
    workdirs = handles.workdirs
    lines: list[str] = [
        "",
        "---",
        "[Deterministic pre-compaction index — 由代码扫描生成，必须显式处理]",
    ]
    if workdirs:
        lines.append(f"当前活跃工作目录（最新优先）: {', '.join(workdirs)}")
    if handles.branches:
        lines.append(f"近期分支: {', '.join(handles.branches)}")
    if handles.prs:
        lines.append(f"相关 PR: {', '.join('#' + p for p in handles.prs)}")
    if handles.task_ids:
        lines.append(
            "仍在途的分身 task_id（未收到回包/未取消，必须在 [Task summary] 中列出并说明下一步）: "
            + ", ".join(handles.task_ids)
        )
    else:
        lines.append("仍在途的分身 task_id: 无")
    if handles.job_ids:
        lines.append(
            "仍在途的后台 job_id（未退出/未 kill，必须在 [Task summary] 中列出并说明下一步）: "
            + ", ".join(handles.job_ids)
        )
    else:
        lines.append("仍在途的后台 job_id: 无")
    if numbered:
        lines.append("")
        lines.append(
            "上一轮约束台账（已补稳定编号；仍生效的保留编号，已解除的禁令标 REVOKED，"
            "已完成的一次性任务要求直接移出，不要让旧工作树禁令限制当前工作目录）:"
        )
        lines.append(numbered)
    else:
        lines.append(
            "上一轮约束台账: 无（若当前仍无生效硬约束，[Constraint ledger] 下写 `- (none)`）"
        )
    return CompactionIndex(
        numbered_prior_ledger=numbered,
        prior_entries=entries,
        handles=handles,
        context_block="\n".join(lines),
    )


def _render_compaction_index(
    handles: ActiveHandles,
    prior_ledger: str | None,
    *,
    current_workdir: str | None = None,
) -> CompactionIndex:
    numbered, entries = number_ledger(prior_ledger)
    if current_workdir and current_workdir.strip():
        cw = current_workdir.strip()
        workdirs = (cw, *(d for d in handles.workdirs if d != cw))
        handles = replace(handles, workdirs=workdirs)
    return _format_compaction_index(handles, numbered, entries)


def build_compaction_index(
    events: Sequence[Event],
    prior_ledger: str | None,
    *,
    current_workdir: str | None = None,
) -> CompactionIndex:
    """Build deterministic ledger numbering + active handle context block."""
    return _render_compaction_index(
        extract_active_handles(events),
        prior_ledger,
        current_workdir=current_workdir,
    )


def build_compaction_index_from_messages(
    messages: Sequence[Message], prior_ledger: str | None
) -> CompactionIndex:
    """Build the same deterministic index from a projected message sequence."""
    return _render_compaction_index(
        extract_handles_from_messages(messages), prior_ledger
    )


def _strip_epoch_fold_for_projection(events: Sequence[Event]) -> list[Event]:
    out: list[Event] = []
    for ev in events:
        if ev.event_type == EventType.COMPACTION and "fold_before_seq" in ev.payload:
            payload = {k: v for k, v in ev.payload.items() if k != "fold_before_seq"}
            out.append(replace(ev, payload=payload))
        else:
            out.append(ev)
    return out


def request_token_estimate(request: CandidateRequest) -> int:
    """Estimate request tokens with the same bytes/3 ratio as the model router."""
    return max(1, len(request.canonical_bytes()) // 3)


def surface_token_estimate(
    events: Sequence[Event],
    loop_cfg: LoopConfig,
    *,
    session_id: str,
    turn: int,
    step: int,
) -> int:
    """Estimate projected surface tokens after committing compaction events."""
    projection = project_events(
        events,
        session_id=session_id,
        turn=turn,
        step=step,
        config=loop_cfg,
        tools=(),
    )
    return request_token_estimate(projection.request)


def unfolded_surface_token_estimate(
    events: Sequence[Event],
    loop_cfg: LoopConfig,
    *,
    session_id: str,
    turn: int,
    step: int = 1,
) -> int:
    """Comparable pre-compaction token estimate with tool-result folding disabled."""
    unfolded_cfg = replace(loop_cfg, tool_result_fold_bytes=0)
    return surface_token_estimate(
        _strip_epoch_fold_for_projection(events),
        unfolded_cfg,
        session_id=session_id,
        turn=turn,
        step=step,
    )


def build_unfolded_compaction_request(
    events: Sequence[Event],
    loop_cfg: LoopConfig,
    *,
    session_id: str = "compaction",
    turn: int | None = None,
    step: int = 1,
    prior_ledger: str | None = None,
    system_prompt: str | None = None,
    current_workdir: str | None = None,
    extra_instruction: str = "",
    max_tokens: int = COMPACTION_V2_MAX_TOKENS,
    precomputed_index: CompactionIndex | None = None,
) -> tuple[CandidateRequest, CompactionIndex]:
    """Build a tool-free compaction request over unfolded tool outputs."""
    index = precomputed_index or build_compaction_index(
        events, prior_ledger, current_workdir=current_workdir
    )
    comp_cfg = replace(
        loop_cfg,
        system_prompt=(
            system_prompt if system_prompt is not None else loop_cfg.system_prompt
        ),
        tool_result_fold_bytes=0,
        compaction_prompt=COMPACTION_V2_SYSTEM_PROMPT,
        compaction_ledger_enabled=False,
        compaction_parameters=compaction_v2_parameters(max_tokens=max_tokens),
    )
    projection_events = _strip_epoch_fold_for_projection(events)
    projection = project_events(
        projection_events,
        session_id=session_id,
        turn=turn if turn is not None else (events[-1].turn if events else 1),
        step=step,
        config=comp_cfg,
        tools=(),
    )
    base_request = make_compaction_request(
        projection, comp_cfg, prior_ledger=None
    )
    prompt_msg = base_request.messages[-1]
    instruction = prompt_msg.content + index.context_block
    if extra_instruction.strip():
        instruction += (
            "\n\n[上一次压缩输出未通过确定性校验，请修正以下问题后重新完整输出两个标题]\n"
            + extra_instruction.strip()
        )
    messages = (
        *base_request.messages[:-1],
        Message(role="user", content=instruction),
    )
    request = replace(
        base_request,
        messages=messages,
        tools=(),
        parameters=merge_parameters(
            base_request.parameters,
            compaction_v2_parameters(max_tokens=max_tokens),
        ),
    )
    return request, index


def parse_compaction_output_v2(text: str) -> ParsedCompaction:
    """Parse v2 output, distinguishing missing ledger header from explicit empty."""
    cleaned = text.strip()
    ledger_match = _LEDGER_HEADING_RE.search(cleaned)
    summary_match = _SUMMARY_HEADING_RE.search(cleaned)
    summary = ""
    ledger = ""
    explicitly_empty = False

    # Split only on the two known section headings so bracketed lines inside
    # the summary (e.g. [TODO], [execution_receipt: ...]) are preserved verbatim.
    if summary_match is not None:
        summary_end = (
            ledger_match.start()
            if ledger_match is not None and ledger_match.start() > summary_match.end()
            else len(cleaned)
        )
        summary = cleaned[summary_match.end() : summary_end].strip()

    if ledger_match is not None:
        if summary_match is not None and summary_match.start() < ledger_match.end():
            # Reversed heading order: never swallow summary into ledger.
            if ledger_match.start() >= summary_match.end():
                summary = cleaned[summary_match.end() : ledger_match.start()].strip()
            body = cleaned[ledger_match.end() :].strip()
        else:
            end = summary_match.start() if summary_match is not None else len(cleaned)
            body = cleaned[ledger_match.end() : end].strip()
        if body and _is_none_ledger_body(body):
            ledger = ""
            explicitly_empty = True
        elif body:
            ledger = body

    return ParsedCompaction(
        summary=summary,
        ledger=ledger,
        has_ledger_header=ledger_match is not None,
        has_summary_header=summary_match is not None,
        ledger_explicitly_empty=explicitly_empty,
    )


def storage_ledger(ledger: str | None) -> str:
    """Persist explicit empty ledgers as `- (none)` so nextloop never revives older ones."""
    if ledger is None or not ledger.strip():
        return EMPTY_LEDGER_SENTINEL
    return ledger.strip()


def normalize_compaction_output(
    raw_text: str,
    *,
    prior_ledger: str | None = None,
    handles: ActiveHandles | None = None,
) -> str:
    """Render canonical two-section text compatible with nextloop's parser."""
    parsed = parse_compaction_output_v2(raw_text)
    if parsed.has_ledger_header and parsed.ledger_explicitly_empty:
        ledger_body = EMPTY_LEDGER_SENTINEL
    elif parsed.has_ledger_header and parsed.ledger:
        ledger_body = parsed.ledger
    else:
        # Missing heading or blank section: inherit prior ledger, never wipe it.
        numbered, _ = number_ledger(prior_ledger)
        raw_prior = (prior_ledger or "").strip()
        ledger_body = numbered or raw_prior or EMPTY_LEDGER_SENTINEL
    summary_body = _OPEN_HANDLES_MARKER_RE.sub("", parsed.summary).rstrip()
    if handles is not None:
        summary_body = f"{summary_body}\n\n{encode_open_handles_marker(handles)}"
    return f"[Constraint ledger]\n{ledger_body}\n\n[Task summary]\n{summary_body}"


def count_ledger_items(ledger: str) -> int:
    if not ledger or not ledger.strip() or _is_none_ledger_body(ledger):
        return 0
    return sum(1 for line in ledger.splitlines() if line.strip())


def _finish_reason_name(reason: FinishReason | str | None) -> str:
    if reason is None:
        return "unknown"
    return str(getattr(reason, "value", reason)).strip().lower() or "unknown"


def validate_compaction_output(
    text: str,
    *,
    finish_reason: FinishReason | str | None,
    index: CompactionIndex,
) -> CompactionGateReport:
    """Deterministic gate G: truncation, headers, ledger coverage, open handles."""
    reason = _finish_reason_name(finish_reason)
    parsed = parse_compaction_output_v2(text)
    issues: list[str] = []
    hints: list[str] = []

    if reason == FinishReason.LENGTH.value:
        issues.append("finish_reason=length (truncated)")
        hints.append("上一次输出因达到 token 上限被截断；请精简措辞但完整保留所有硬约束与在途句柄。")
    if not parsed.has_summary_header or not parsed.summary:
        issues.append("missing or empty [Task summary]")
        hints.append("必须包含 `[Task summary]` 标题且正文非空。")
    if not parsed.has_ledger_header:
        issues.append("missing [Constraint ledger] header")
        hints.append("必须包含 `[Constraint ledger]` 标题（若无生效约束写 `- (none)`）。")

    required_handles = (*index.handles.task_ids, *index.handles.job_ids)
    missing_handles = tuple(h for h in required_handles if h not in parsed.summary)
    handle_recall = (
        1.0
        if not required_handles
        else (len(required_handles) - len(missing_handles)) / len(required_handles)
    )
    if missing_handles:
        issues.append("missing active handles: " + ", ".join(missing_handles))
        hints.append(
            "以下在途句柄未出现在 [Task summary] 中，请逐一列出并说明当前状态与下一步: "
            + ", ".join(missing_handles)
        )

    active_prior = tuple(e.cid for e in index.prior_entries if not e.revoked)
    combined_ledger = parsed.ledger
    blank_ledger_section = (
        parsed.has_ledger_header
        and not parsed.ledger
        and not parsed.ledger_explicitly_empty
    )
    missing_cids: tuple[str, ...] = ()
    if not active_prior or parsed.ledger_explicitly_empty:
        ledger_coverage = 1.0
    else:
        present = {f"[C{int(m.group(1)):03d}]" for m in _CID_RE.finditer(combined_ledger)}
        missing_cids = tuple(cid for cid in active_prior if cid not in present)
        ledger_coverage = (len(active_prior) - len(missing_cids)) / len(active_prior)
        if blank_ledger_section:
            issues.append("blank [Constraint ledger] section with active prior ledger")
            hints.append(
                "请保留仍生效的 `[Cxxx]` 条目，或逐条标 REVOKED；"
                "若确无约束请显式写 `- (none)`，不要将台账留空。"
            )
        elif ledger_coverage < 0.5:
            issues.append(
                f"prior ledger coverage {ledger_coverage:.0%} < 50%; missing: "
                + ", ".join(missing_cids)
            )
        if missing_cids and not blank_ledger_section:
            hints.append(
                "旧台账中的以下编号未在新台账中出现，请保留仍生效的条目，或将已失效/已完成的标注 `[REVOKED]`（"
                "若确实全部已解除可写 `- (none)`）: " + ", ".join(missing_cids)
            )

    return CompactionGateReport(
        ok=not issues,
        issues=tuple(issues),
        retry_hint="\n".join(f"- {h}" for h in hints),
        parsed=parsed,
        ledger_coverage=ledger_coverage,
        handle_recall=handle_recall,
        missing_handles=missing_handles,
        missing_ledger_ids=missing_cids,
    )


def usage_dict(usage: ModelUsage | Mapping[str, Any] | None) -> dict[str, int]:
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
    if isinstance(usage, ModelUsage):
        return {
            "input_tokens": int(usage.input_tokens or 0),
            "output_tokens": int(usage.output_tokens or 0),
            "cached_input_tokens": int(usage.cached_input_tokens or 0),
        }
    return {
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "cached_input_tokens": int(usage.get("cached_input_tokens") or 0),
    }


def _extract_attempt_telemetry(
    events: Sequence[NewEvent],
) -> tuple[str, FinishReason | None, dict[str, int], float]:
    for ev in reversed(events):
        if ev.event_type != EventType.ASSISTANT_ATTEMPT:
            continue
        payload = ev.payload
        output = str(payload.get("output") or "")
        raw_reason = payload.get("finish_reason")
        reason = (
            FinishReason(str(raw_reason))
            if isinstance(raw_reason, str) and raw_reason
            else None
        )
        raw_usage = payload.get("usage")
        usage = usage_dict(raw_usage if isinstance(raw_usage, Mapping) else None)
        duration = float(payload.get("duration_ms") or 0.0)
        return output, reason, usage, duration
    return "", None, usage_dict(None), 0.0


def _previous_compaction_seq(events: Sequence[Event]) -> int | None:
    for ev in reversed(events):
        if ev.event_type == EventType.COMPACTION and ev.surface_op == SurfaceOp.EPOCH:
            return ev.seq
    return None


def _resolve_ledger(
    parsed: ParsedCompaction, index: CompactionIndex, prior_ledger: str | None
) -> str:
    if not parsed.has_ledger_header or (
        not parsed.ledger and not parsed.ledger_explicitly_empty
    ):
        numbered = index.numbered_prior_ledger
        raw_prior = (prior_ledger or "").strip()
        return numbered or raw_prior
    if parsed.ledger_explicitly_empty:
        return ""
    return parsed.ledger


async def run_compaction_v2(
    caller: ModelCaller,
    surface: Sequence[Event],
    loop_cfg: LoopConfig,
    *,
    session_id: str = "compaction",
    turn: int | None = None,
    prior_ledger: str | None = None,
    current_workdir: str | None = None,
    system_prompt: str | None = None,
    cancel: asyncio.Event | None = None,
    alive_task_ids: AliveTaskFilter | None = None,
) -> CompactionRunResult:
    """Run N0 (unfolded index + request) -> LLM -> G (gate) -> 1 targeted retry."""
    started = time.monotonic()
    cancel_ev = cancel if cancel is not None else asyncio.Event()
    index = await _filter_alive_handles(
        build_compaction_index(surface, prior_ledger, current_workdir=current_workdir),
        alive_task_ids,
    )
    request, index = build_unfolded_compaction_request(
        surface,
        loop_cfg,
        session_id=session_id,
        turn=turn,
        prior_ledger=prior_ledger,
        system_prompt=system_prompt,
        current_workdir=current_workdir,
        precomputed_index=index,
    )
    pre_tokens = request_token_estimate(request)
    prev_seq = _previous_compaction_seq(surface)
    last_error: str | None = None
    retry_count = 0
    raw_output = ""
    finish_reason: FinishReason | None = None
    usage = usage_dict(None)
    attempt_events: list[NewEvent] = []
    gate = validate_compaction_output(
        "", finish_reason=FinishReason.ERROR, index=index
    )

    for attempt in range(2):
        if attempt > 0:
            retry_count = attempt
            request, index = build_unfolded_compaction_request(
                surface,
                loop_cfg,
                session_id=session_id,
                turn=turn,
                prior_ledger=prior_ledger,
                system_prompt=system_prompt,
                current_workdir=current_workdir,
                extra_instruction=gate.retry_hint,
                max_tokens=COMPACTION_V2_RETRY_MAX_TOKENS,
                precomputed_index=index,
            )
        with compaction_request_scope():
            result = await caller.call(
                request,
                cancel_ev,
                purpose="compaction",
            )
        attempt_events.extend(result.events)
        attempt_output, attempt_reason, attempt_usage, _ = _extract_attempt_telemetry(
            result.events
        )
        raw_output = (
            (result.response.content or result.response.refusal or "")
            if result.response is not None
            else attempt_output
        )
        finish_reason = (
            result.response.finish_reason
            if result.response is not None
            else attempt_reason
        )
        usage = (
            usage_dict(result.response.usage)
            if result.response is not None and result.response.usage is not None
            else attempt_usage
        )
        if result.error is not None:
            last_error = str(result.error)
        if result.cancelled or (cancel is not None and cancel.is_set()):
            gate = validate_compaction_output(
                raw_output, finish_reason=FinishReason.CANCELLED, index=index
            )
            last_error = last_error or "compaction cancelled"
            break
        gate = validate_compaction_output(
            raw_output, finish_reason=finish_reason, index=index
        )
        if result.error is None and gate.ok:
            last_error = None
            break
        if not gate.ok:
            last_error = "; ".join(gate.issues)

    duration_ms = round((time.monotonic() - started) * 1000, 3)
    ok = last_error is None and gate.ok
    ledger = _resolve_ledger(gate.parsed, index, prior_ledger) if ok else ""
    summary = gate.parsed.summary if ok else ""
    if ok:
        normalized = normalize_compaction_output(
            raw_output,
            prior_ledger=prior_ledger,
            handles=prune_terminal_handles(index.handles, gate.parsed.summary),
        )
        _, _, summary = normalized.partition("\n\n[Task summary]\n")
    return CompactionRunResult(
        ok=ok,
        summary=summary,
        ledger=ledger,
        raw_output=raw_output,
        finish_reason=_finish_reason_name(finish_reason),
        usage=usage,
        duration_ms=duration_ms,
        retry_count=retry_count,
        pre_tokens=pre_tokens,
        ledger_item_count=count_ledger_items(ledger),
        prev_compaction_seq=prev_seq,
        gate=gate,
        index=index,
        request=request,
        attempt_events=tuple(attempt_events),
        error=last_error,
    )


def build_fallback_compaction_event(
    surface: Sequence[Event],
    *,
    source_seqs: Sequence[int],
    retained_from_seq: int,
    turn: int,
    step: int,
    prior_ledger: str | None = None,
    current_workdir: str | None = None,
    index: CompactionIndex | None = None,
) -> NewEvent:
    """Non-destructive deterministic snapshot when the LLM gate fails."""
    idx = index or build_compaction_index(
        surface, prior_ledger, current_workdir=current_workdir
    )
    source_set = set(source_seqs)
    user_lines: list[str] = []
    for ev in surface:
        if ev.seq not in source_set:
            continue
        if ev.event_type == EventType.USER_MESSAGE:
            text = _event_text(ev).strip()
            if text:
                user_lines.append(f"[seq {ev.seq}] {text}")
        elif ev.event_type == EventType.INPUT_ACCEPTED:
            text = _event_text(ev).strip()
            if text:
                user_lines.append(f"[seq {ev.seq} input] {text}")

    ledger_body = idx.numbered_prior_ledger or EMPTY_LEDGER_SENTINEL
    coord_lines: list[str] = []
    if idx.handles.workdirs:
        coord_lines.append("- 当前工作目录: " + ", ".join(idx.handles.workdirs))
    if idx.handles.task_ids:
        coord_lines.append("- 在途分身 task_id: " + ", ".join(idx.handles.task_ids))
    if idx.handles.job_ids:
        coord_lines.append("- 在途后台 job_id: " + ", ".join(idx.handles.job_ids))
    if idx.handles.branches:
        coord_lines.append("- 分支: " + ", ".join(idx.handles.branches))
    if idx.handles.prs:
        coord_lines.append("- PR: " + ", ".join("#" + p for p in idx.handles.prs))

    summary_parts = [
        "（确定性降级快照：压缩模型未通过校验门，保留旧台账与本区间用户消息原文，未丢失原文事件。）",
        *coord_lines,
        "",
        "本区间用户消息原文:",
        *(user_lines or ["- (none)"]),
    ]
    summary = "\n".join(summary_parts)
    return NewEvent(
        event_type=EventType.COMPACTION,
        turn=turn,
        step=step,
        surface_op=SurfaceOp.EPOCH,
        payload={
            "summary": summary,
            "ledger": ledger_body,
            "source_seqs": list(source_seqs),
            "retained_from_seq": retained_from_seq,
            "trigger": "auto_fallback",
            "profile": COMPACTION_V2_PROFILE,
        },
    )


_NEXTLOOP_LEDGER_PROMPT_SUFFIX = "\n\nOutput exactly two sections in order:"


def is_v2_compaction_request(request: CandidateRequest) -> bool:
    """Detect nextloop driver's auto-compaction request carrying the v2 SP."""
    if not request.messages or request.messages[-1].role != "user":
        return False
    content = request.messages[-1].content
    prompt_matches = content == COMPACTION_V2_SYSTEM_PROMPT or content.startswith(
        COMPACTION_V2_SYSTEM_PROMPT + _NEXTLOOP_LEDGER_PROMPT_SUFFIX
    )
    return (
        prompt_matches
        and request.parameters.get("thinking") == {"type": "disabled"}
        and request.parameters.get("reasoning_effort") == "low"
        and request.parameters.get("max_tokens") == COMPACTION_V2_MAX_TOKENS
    )


def wrap_provider_for_compaction_v2(
    provider: ModelProvider,
    *,
    context_window: int = 0,
    alive_task_ids: AliveTaskFilter | None = None,
) -> ModelProvider:
    """Wrap `provider` only when `NIKA_COMPACTION_PROFILE=v2` is active."""
    if resolve_compaction_profile() != COMPACTION_V2_PROFILE:
        return provider
    if isinstance(provider, CompactionV2Provider):
        if context_window and provider._context_window != context_window:
            return CompactionV2Provider(
                provider._inner,
                context_window=context_window,
                alive_task_ids=alive_task_ids or provider._alive_task_ids,
            )
        return provider
    return CompactionV2Provider(
        provider, context_window=context_window, alive_task_ids=alive_task_ids
    )


class CompactionV2Provider(ModelProvider):
    """Provider wrapper bringing auto-compaction onto the v2 index + gate path."""

    def __init__(
        self,
        inner: ModelProvider,
        *,
        context_window: int = 0,
        alive_task_ids: AliveTaskFilter | None = None,
    ) -> None:
        self._inner = inner
        self._context_window = context_window
        self._alive_task_ids = alive_task_ids

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def with_model(self, alias: str) -> CompactionV2Provider:
        fn = getattr(self._inner, "with_model", None)
        if not callable(fn):
            raise AttributeError("underlying provider does not support with_model")
        cloned: ModelProvider = fn(alias)
        return CompactionV2Provider(
            cloned,
            context_window=self._context_window,
            alive_task_ids=self._alive_task_ids,
        )

    def with_parameters(
        self, extra_parameters: Mapping[str, Any]
    ) -> CompactionV2Provider:
        fn = getattr(self._inner, "with_parameters", None)
        if not callable(fn):
            raise AttributeError(
                "underlying provider does not support with_parameters"
            )
        cloned: ModelProvider = fn(extra_parameters)
        return CompactionV2Provider(
            cloned,
            context_window=self._context_window,
            alive_task_ids=self._alive_task_ids,
        )

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int = 1,
        cancel: asyncio.Event | None = None,
    ) -> ModelResponse:
        return await self._dispatch(
            request, attempt=attempt, cancel=cancel, emit=None
        )

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int = 1,
        cancel: asyncio.Event | None = None,
        emit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> ModelResponse:
        return await self._dispatch(
            request, attempt=attempt, cancel=cancel, emit=emit
        )

    async def _call_inner(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event | None,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        cancel_ev = cancel if cancel is not None else asyncio.Event()
        stream_fn = getattr(self._inner, "complete_with_preview", None)
        if emit is not None and callable(stream_fn):
            streamed: ModelResponse = await stream_fn(
                request, attempt=attempt, cancel=cancel_ev, emit=emit
            )
            return streamed
        return await self._inner.complete(
            request, attempt=attempt, cancel=cancel_ev
        )

    def _build_auto_request(
        self,
        request: CandidateRequest,
        index: CompactionIndex,
        *,
        retry_hint: str = "",
        max_tokens: int = COMPACTION_V2_MAX_TOKENS,
    ) -> CandidateRequest:
        instruction = COMPACTION_V2_SYSTEM_PROMPT + index.context_block
        if retry_hint.strip():
            instruction += (
                "\n\n[上一次压缩输出未通过确定性校验，请修正以下问题后重新完整输出两个标题]\n"
                + retry_hint.strip()
            )
        return replace(
            request,
            messages=(
                *request.messages[:-1],
                Message(role="user", content=instruction),
            ),
            tools=(),
            parameters=merge_parameters(
                request.parameters,
                compaction_v2_parameters(max_tokens=max_tokens),
            ),
        )

    def _window_budget(self, pre_tokens: int, ceiling: int) -> int:
        if self._context_window <= 0:
            return ceiling
        remaining = self._context_window - pre_tokens - 1024
        return min(ceiling, max(4096, remaining))

    async def _dispatch(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event | None,
        emit: Callable[[Mapping[str, Any]], None] | None,
    ) -> ModelResponse:
        if not is_v2_compaction_request(request):
            return await self._call_inner(
                request, attempt=attempt, cancel=cancel, emit=emit
            )

        started = time.monotonic()
        prior_ledger = extract_prior_ledger_from_messages(request.messages)
        history_msgs = (
            request.messages[1:-1]
            if len(request.messages) >= 2
            and request.messages[0].role == "system"
            else request.messages[:-1]
        )
        index = await _filter_alive_handles(
            build_compaction_index_from_messages(history_msgs, prior_ledger),
            self._alive_task_ids,
        )
        retry_count = 0
        outgoing = self._build_auto_request(request, index)
        pre_tokens = request_token_estimate(outgoing)
        initial_budget = self._window_budget(pre_tokens, COMPACTION_V2_MAX_TOKENS)
        if initial_budget != COMPACTION_V2_MAX_TOKENS:
            outgoing = self._build_auto_request(
                request, index, max_tokens=initial_budget
            )

        # Never stream internal compaction attempts (failed attempt + retry
        # would concatenate in the preview channel).
        with compaction_request_scope():
            response = await self._call_inner(
                outgoing, attempt=attempt, cancel=cancel, emit=None
            )
        gate = validate_compaction_output(
            response.content,
            finish_reason=response.finish_reason,
            index=index,
        )
        cancelled = cancel is not None and cancel.is_set()
        retry_error: str | None = None
        if not gate.ok and not cancelled:
            retry_count = 1
            retry_req = self._build_auto_request(
                request,
                index,
                retry_hint=gate.retry_hint,
                max_tokens=self._window_budget(
                    pre_tokens, COMPACTION_V2_RETRY_MAX_TOKENS
                ),
            )
            try:
                with compaction_request_scope():
                    response = await self._call_inner(
                        retry_req, attempt=attempt, cancel=cancel, emit=None
                    )
                gate = validate_compaction_output(
                    response.content,
                    finish_reason=response.finish_reason,
                    index=index,
                )
            except Exception as exc:  # noqa: BLE001 - never crash turn on retry
                retry_error = f"{type(exc).__name__}: {exc}"
                logger.warning("compaction_v2 retry call failed: %s", retry_error)
            cancelled = cancel is not None and cancel.is_set()

        accepted = gate.ok and retry_error is None and not cancelled
        telemetry = {
            "trigger": "auto",
            "profile": COMPACTION_V2_PROFILE,
            "session_id": request.session_id,
            "turn": request.turn,
            "step": request.step,
            "pre_tokens": pre_tokens,
            "usage": usage_dict(response.usage),
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
            "finish_reason": _finish_reason_name(response.finish_reason),
            "retry_count": retry_count,
            "gate_ok": accepted,
            "gate_issues": list(gate.issues),
        }
        if retry_error is not None:
            telemetry["retry_error"] = retry_error
        AUTO_COMPACTION_TELEMETRY.append(telemetry)
        logger.info("compaction_v2_auto %s", json.dumps(telemetry, ensure_ascii=False))

        if accepted:
            normalized = normalize_compaction_output(
                response.content,
                prior_ledger=prior_ledger,
                handles=prune_terminal_handles(index.handles, gate.parsed.summary),
            )
            return replace(response, content=normalized)
        # Reject half-written/truncated output: empty content makes
        # nextloop.valid_compaction return False, preserving original history.
        logger.warning(
            "compaction_v2 gate rejected auto-compaction (retries=%d): %s",
            retry_count,
            "; ".join(gate.issues) or retry_error or "cancelled",
        )
        return replace(response, content="")
