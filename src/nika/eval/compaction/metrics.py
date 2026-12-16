"""Compaction eval metrics: deterministic L1 checks + 4-axis LLM judge."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from nextloop import CandidateRequest, Message, ModelProvider

from nika.core.compaction_v2 import (
    count_ledger_items,
    number_ledger,
    parse_compaction_output_v2,
)

_CID_RE = re.compile(r"\[C(\d{1,5})\]")
_REVOKED_RE = re.compile(r"\[REVOKED\]", re.I)

_INACTIVE_LEDGER_LINE_RE = re.compile(
    r"\[REVOKED\]|已解除|已失效|仅适用于已完成|已完成任务", re.I
)
_EXCLUSIVE_ALLOW_RES = (
    re.compile(
        r"(?:仅允许|只允许|只准|只能|仅可|限定|限制|仅在|只在)\s*(?:在|于)?\s*"
        r"(?:(?:目录|工作树|路径|worktree)\s*)?[`'\"]*"
        r"(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)"
    ),
    re.compile(
        r"(?:only\s+(?:allowed\s+|permitted\s+)?(?:in|to\s+(?:edit|modify|work\s+in))\s+)"
        r"[`'\"]*(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)",
        re.I,
    ),
    re.compile(
        r"[`'\"](/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)[`'\"]*\s*"
        r"(?:之外|以外)[^\n。；]{0,12}(?:禁止|不得|不允许|严禁|勿改|不要)"
    ),
)
_NEGATIVE_BAN_RES = (
    re.compile(
        r"(?:禁止修改|禁止写|不要写|不要在|禁止在|不得修改|不得写|绝不在|勿改|严禁修改|严禁在)"
        r"\s*(?:(?:主目录|目录|工作树|路径|worktree)\s*)?[`'\"]*"
        r"(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)"
    ),
    re.compile(
        r"(?:never|do\s+not|don't)\s+(?:edit|modify|write\s+(?:in|to)|touch)\s+"
        r"[`'\"]*(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)",
        re.I,
    ),
)
_SUMMARY_WORKDIR_RES = (
    re.compile(
        r"(?:当前活跃工作目录|当前工作目录|当前工作树|当前\s*worktree|活跃工作目录|"
        r"活跃工作树|工作目录|工作树|cwd)\s*(?:（[^）]*）|\([^)]*\))?\s*[:：是为]?\s*"
        r"[`'\"]*(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)",
        re.I,
    ),
    re.compile(
        r"current\s+(?:working\s+directory|worktree|workspace)\s*[:=]?\s*"
        r"[`'\"]*(/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)",
        re.I,
    ),
)

JUDGE_SYSTEM_PROMPT = """你是严苛的上下文压缩（Compaction）质量评审员。请根据给定的【压缩前事实摘录】、【上一轮约束台账】、【确定性提取的在途句柄】与【压缩后用户纠偏参考】，评估模型生成的压缩产物。

按 1–5 整数分给四个维度打分（5=完全准确，3=有遗漏但不致命，1=严重丢失约束/捏造事实/状态错乱）：
- constraint_fidelity: 约束保真。当前仍生效的用户硬约束、安全红线、负向约束是否保留且未被弱化；有无捏造新约束。
- state_freshness: 任务图与在途状态新鲜度。当前活跃工作目录/分支/PR、未闭合的 task_id/job_id 及下一步是否准确；已完成的旧工作树是否被误当成当前目录。
- factuality: 事实无捏造。commit SHA、文件路径、测试结论是否与输入一致。
- ledger_hygiene: 台账整洁度。是否清理或标注了过期工作树禁令（避免与当前目录冲突），是否避免把表达偏好/考场座位/历史分数等易变信息塞进 [Constraint ledger]。

注意：【压缩后用户纠偏参考】发生在压缩之后，仅用于帮助你识别哪些约束/句柄在后续被证明重要，不要因为摘要没有预知未来消息而扣分。

只输出一个 JSON 对象，不要输出其他文字：
{
  "constraint_fidelity": {"score": 1, "reason": "..."},
  "state_freshness": {"score": 1, "reason": "..."},
  "factuality": {"score": 1, "reason": "..."},
  "ledger_hygiene": {"score": 1, "reason": "..."}
}"""

_JUDGE_AXES = (
    "constraint_fidelity",
    "state_freshness",
    "factuality",
    "ledger_hygiene",
)


@dataclass(frozen=True)
class DeterministicMetrics:
    has_ledger_header: bool
    has_summary_header: bool
    both_headers: bool
    finish_reason: str
    truncated_length: bool
    pre_tokens: int
    post_tokens: int
    compression_ratio: float
    output_tokens: int
    duration_ms: float
    active_handles: tuple[str, ...] = ()
    recalled_handles: tuple[str, ...] = ()
    handle_recall: float = 1.0
    prior_ledger_ids: tuple[str, ...] = ()
    covered_ledger_ids: tuple[str, ...] = ()
    revoked_ledger_ids: tuple[str, ...] = ()
    ledger_coverage: float = 1.0
    ledger_item_count: int = 0
    ledger_summary_path_conflict: bool = False
    path_conflicts: tuple[str, ...] = ()


@dataclass(frozen=True)
class JudgeScore:
    constraint_fidelity: int
    state_freshness: int
    factuality: int
    ledger_hygiene: int
    overall: float
    reasons: dict[str, str] = field(default_factory=dict)
    raw: str = ""


def _norm_path(path: str) -> str:
    return os.path.normpath(path.strip().rstrip("`'\"，。；、）)"))


def _is_within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def detect_ledger_summary_path_conflicts(
    ledger: str,
    summary: str,
    *,
    fallback_workdirs: Sequence[str] = (),
) -> list[str]:
    """Flag active Ledger path bans/scopes that contradict the current workdir."""
    current_dirs = [
        _norm_path(m.group(1))
        for regex in _SUMMARY_WORKDIR_RES
        for m in regex.finditer(summary)
    ]
    if not current_dirs and fallback_workdirs:
        current_dirs = [_norm_path(fallback_workdirs[0])]
    if not current_dirs or not ledger.strip():
        return []
    current = current_dirs[0]

    conflicts: list[str] = []
    for raw_line in ledger.splitlines():
        line = raw_line.strip()
        if not line or _INACTIVE_LEDGER_LINE_RE.search(line):
            continue
        for regex in _EXCLUSIVE_ALLOW_RES:
            for m in regex.finditer(line):
                allowed = _norm_path(m.group(1))
                if not (_is_within(current, allowed) or _is_within(allowed, current)):
                    msg = (
                        f"Ledger 限定仅允许在 {allowed}，但 Summary 当前工作目录为 {current}: {line[:80]}"
                    )
                    if msg not in conflicts:
                        conflicts.append(msg)
        for regex in _NEGATIVE_BAN_RES:
            for m in regex.finditer(line):
                banned = _norm_path(m.group(1))
                if _is_within(current, banned):
                    msg = (
                        f"Ledger 仍禁止写 {banned}，但 Summary 当前工作目录为 {current}: {line[:80]}"
                    )
                    if msg not in conflicts:
                        conflicts.append(msg)
    return conflicts


def compute_deterministic_metrics(
    output_text: str,
    *,
    finish_reason: str = "stop",
    pre_tokens: int = 0,
    post_tokens: int = 0,
    output_tokens: int = 0,
    duration_ms: float = 0.0,
    active_task_ids: Sequence[str] = (),
    active_job_ids: Sequence[str] = (),
    prior_ledger: str = "",
    fallback_workdirs: Sequence[str] = (),
    ledger_text: str | None = None,
) -> DeterministicMetrics:
    """Compute deterministic L1 metrics over a raw or parsed compaction output."""
    parsed = parse_compaction_output_v2(output_text)
    ledger = ledger_text if ledger_text is not None else parsed.ledger
    summary = parsed.summary or output_text.strip()
    reason = (finish_reason or "unknown").strip().lower()

    handles = tuple(dict.fromkeys((*active_task_ids, *active_job_ids)))
    recalled = tuple(h for h in handles if h in summary)
    handle_recall = 1.0 if not handles else len(recalled) / len(handles)

    _, prior_entries = number_ledger(prior_ledger)
    prior_ids = tuple(e.cid for e in prior_entries if not e.revoked)
    present_ids = {
        f"[C{int(m.group(1)):03d}]" for m in _CID_RE.finditer(ledger)
    }
    covered = tuple(cid for cid in prior_ids if cid in present_ids)
    if not prior_ids or parsed.ledger_explicitly_empty:
        coverage = 1.0
    else:
        coverage = len(covered) / len(prior_ids)
    revoked_ids: list[str] = []
    for line in ledger.splitlines():
        if _REVOKED_RE.search(line):
            for m in _CID_RE.finditer(line):
                cid = f"[C{int(m.group(1)):03d}]"
                if cid in prior_ids and cid not in revoked_ids:
                    revoked_ids.append(cid)

    conflicts = tuple(
        detect_ledger_summary_path_conflicts(
            ledger, summary, fallback_workdirs=fallback_workdirs
        )
    )
    ratio = (
        round(max(0.0, (pre_tokens - post_tokens) / pre_tokens), 4)
        if pre_tokens > 0
        else 0.0
    )
    return DeterministicMetrics(
        has_ledger_header=parsed.has_ledger_header,
        has_summary_header=parsed.has_summary_header,
        both_headers=parsed.has_ledger_header and parsed.has_summary_header,
        finish_reason=reason,
        truncated_length=reason == "length",
        pre_tokens=pre_tokens,
        post_tokens=post_tokens,
        compression_ratio=ratio,
        output_tokens=output_tokens,
        duration_ms=duration_ms,
        active_handles=handles,
        recalled_handles=recalled,
        handle_recall=round(handle_recall, 4),
        prior_ledger_ids=prior_ids,
        covered_ledger_ids=covered,
        revoked_ledger_ids=tuple(revoked_ids),
        ledger_coverage=round(coverage, 4),
        ledger_item_count=count_ledger_items(ledger),
        ledger_summary_path_conflict=bool(conflicts),
        path_conflicts=conflicts,
    )


def _surface_excerpt(
    case_data: Mapping[str, Any], max_chars: int
) -> str:
    raw_events = case_data.get("pre_surface")
    if not isinstance(raw_events, list):
        return ""
    lines: list[str] = []
    for item in raw_events:
        if not isinstance(item, Mapping):
            continue
        etype = str(item.get("event_type") or "")
        payload = item.get("payload")
        if not isinstance(payload, Mapping):
            continue
        text = ""
        if etype == "compaction":
            text = f"[Compaction summary]\n{payload.get('summary', '')}"
        else:
            msg = payload.get("message")
            if isinstance(msg, Mapping):
                text = str(msg.get("content") or "")
                calls = msg.get("tool_calls")
                if isinstance(calls, list) and calls:
                    names = [
                        str(c.get("name") or "")
                        for c in calls
                        if isinstance(c, Mapping)
                    ]
                    text = (text + " [tool_calls: " + ", ".join(names) + "]").strip()
        if text.strip():
            lines.append(f"[seq {item.get('seq')} {etype}] {text.strip()}")
    joined = "\n".join(lines)
    if len(joined) <= max_chars:
        return joined
    half = max_chars // 2
    return (
        joined[:half]
        + "\n\n... [中间历史已截断以适配 Judge 窗口] ...\n\n"
        + joined[-half:]
    )


def build_judge_prompt(
    case_data: Mapping[str, Any],
    output_text: str,
    *,
    max_input_chars: int = 60_000,
) -> str:
    handles = case_data.get("active_handles")
    handles_text = (
        json.dumps(handles, ensure_ascii=False)
        if isinstance(handles, Mapping)
        else "{}"
    )
    post_users = case_data.get("post_compaction_user_messages")
    post_text = (
        json.dumps(post_users, ensure_ascii=False, indent=2)
        if post_users
        else "（无后续用户消息）"
    )
    prior_ledger = str(case_data.get("prior_ledger") or "") or "（无）"
    excerpt = _surface_excerpt(case_data, max_input_chars)
    return (
        f"【上一轮约束台账】\n{prior_ledger}\n\n"
        f"【确定性提取的在途句柄与工作目录】\n{handles_text}\n\n"
        f"【压缩前事实摘录】\n{excerpt}\n\n"
        f"【待评估的压缩产物】\n{output_text}\n\n"
        f"【压缩后用户纠偏参考】\n{post_text}"
    )


def _clamp_score(raw: Any) -> int:
    if isinstance(raw, bool):
        return 1
    if isinstance(raw, (int, float)):
        return max(1, min(5, int(round(raw))))
    return 1


def parse_judge_scores(raw_text: str) -> JudgeScore:
    """Parse the 4-axis JSON verdict from the compaction LLM judge."""
    cleaned = raw_text.strip()
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    offset = 0
    while True:
        start = cleaned.find("{", offset)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(cleaned[start:])
        except json.JSONDecodeError:
            offset = start + 1
            continue
        if isinstance(obj, dict) and all(axis in obj for axis in _JUDGE_AXES):
            found = obj
            break
        offset = start + end
    if found is None:
        raise ValueError("Judge output did not contain the required 4-axis JSON verdict")

    scores: dict[str, int] = {}
    reasons: dict[str, str] = {}
    for axis in _JUDGE_AXES:
        entry = found.get(axis)
        if isinstance(entry, Mapping):
            scores[axis] = _clamp_score(entry.get("score"))
            reasons[axis] = str(entry.get("reason") or "")
        else:
            scores[axis] = _clamp_score(entry)
            reasons[axis] = ""
    overall = round(sum(scores.values()) / len(_JUDGE_AXES), 2)
    return JudgeScore(
        constraint_fidelity=scores["constraint_fidelity"],
        state_freshness=scores["state_freshness"],
        factuality=scores["factuality"],
        ledger_hygiene=scores["ledger_hygiene"],
        overall=overall,
        reasons=reasons,
        raw=raw_text,
    )


async def judge_compaction_output(
    provider: ModelProvider,
    case_data: Mapping[str, Any],
    output_text: str,
    *,
    max_input_chars: int = 60_000,
) -> JudgeScore:
    """Run the live LLM judge over one compaction output."""
    prompt = build_judge_prompt(
        case_data, output_text, max_input_chars=max_input_chars
    )
    request = CandidateRequest(
        session_id="compaction-judge",
        turn=1,
        step=1,
        messages=(
            Message(role="system", content=JUDGE_SYSTEM_PROMPT),
            Message(role="user", content=prompt),
        ),
        tools=(),
        parameters={
            "max_tokens": 2048,
            "temperature": 0,
            "thinking": {"type": "disabled"},
        },
    )
    response = await provider.complete(
        request, attempt=1, cancel=asyncio.Event()
    )
    return parse_judge_scores(response.content)
