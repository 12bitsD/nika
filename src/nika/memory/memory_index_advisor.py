"""Dry-run Memory.md classifier and slimming diff generator (read-only).

Pure analysis: ``advise_memory_index`` never touches disk. It classifies each
MEMORY.md line into keep-in-prefix (global preferences / safety gates),
domain-detail candidates (move to ``domains/<key>.md``), procedural candidates
(move to Skills), or ephemeral status, and renders a unified diff plus byte
savings so a human can review before any manual migration.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

_KEEP_RE = re.compile(
    r"严禁|禁止|红线|必须|勿|不要|不可|一律|默认.*(?:确认|只读|关闭)|"
    r"偏好|先给结论|本人|授权|未经允许|不得",
    re.IGNORECASE,
)
_EPHEMERAL_RE = re.compile(
    r"PR\s*#\d+.*(?:待|进行中|CI)|sched_[0-9a-f]{6,}|本轮完成|正在推进",
    re.IGNORECASE,
)
_PROC_RE = re.compile(r"^\s*(?:[-*]\s*)?\d+[.)、]|先.+再.+然后|步骤[:：]")
_DOMAIN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "dev_env_toolchain",
        re.compile(
            r"venv|PYTHONPATH|pytest|mypy|ruff|/Users/|/tmp/|git |gh ", re.I
        ),
    ),
    (
        "session_fork_kernel",
        re.compile(r"nextloop|SQLite|FTS|session_id|KV|前缀|compaction", re.I),
    ),
    (
        "frontend_studio",
        re.compile(r"Studio|CDP|Chromium|DOM|前端|拖拽|CSS", re.I),
    ),
    (
        "eval_benchmarks",
        re.compile(r"bench|评测|盲评|token|A/B", re.I),
    ),
    (
        "collab_workflow",
        re.compile(r"分身|派单|Draft PR|换卡|cron|watch", re.I),
    ),
)


@dataclass(frozen=True)
class MemoryAdviceItem:
    """One classified MEMORY.md line."""

    line_no: int
    category: str
    target: str
    reason: str
    text: str


@dataclass(frozen=True)
class MemoryIndexAdvice:
    """Dry-run advice with proposed slim MEMORY.md and unified diff."""

    items: tuple[MemoryAdviceItem, ...]
    proposed_memory_md: str
    unified_diff: str
    stats: Mapping[str, int] = field(default_factory=dict)


def _classify_line(line_no: int, text: str) -> MemoryAdviceItem:
    stripped = text.strip()
    if not stripped:
        return MemoryAdviceItem(
            line_no, "keep_layout", "MEMORY.md", "空行/版式", text
        )
    if stripped.startswith("#"):
        return MemoryAdviceItem(
            line_no, "keep_layout", "MEMORY.md", "标题结构", text
        )
    if _EPHEMERAL_RE.search(stripped):
        return MemoryAdviceItem(
            line_no,
            "ephemeral",
            "archive",
            "含进行中状态/临时编号，不宜常驻前缀",
            text,
        )
    if _KEEP_RE.search(stripped):
        return MemoryAdviceItem(
            line_no,
            "keep_prefix",
            "MEMORY.md",
            "全局偏好或安全门禁，保留在稳定前缀",
            text,
        )
    if _PROC_RE.search(stripped):
        return MemoryAdviceItem(
            line_no,
            "skill_candidate",
            "skills/",
            "可复用步骤，建议沉淀为 Skill 按需加载",
            text,
        )
    for domain, rx in _DOMAIN_RULES:
        if rx.search(stripped):
            return MemoryAdviceItem(
                line_no,
                "domain_detail",
                f"domains/{domain}.md",
                f"领域细节可移入 {domain}，前缀仅留索引",
                text,
            )
    if len(stripped) > 90:
        return MemoryAdviceItem(
            line_no,
            "domain_detail",
            "domains/other_projects.md",
            "长条目细节建议下沉领域文件",
            text,
        )
    return MemoryAdviceItem(
        line_no, "keep_prefix", "MEMORY.md", "简短通用约定", text
    )


def advise_memory_index(memory_md: str) -> MemoryIndexAdvice:
    """Classify MEMORY.md lines and return a dry-run slimming diff."""
    lines = memory_md.splitlines(keepends=True)
    items = tuple(
        _classify_line(i, ln.rstrip("\n")) for i, ln in enumerate(lines, 1)
    )
    kept: list[str] = []
    moved_targets: list[str] = []
    inserted_index = False
    for ln, item in zip(lines, items, strict=True):
        if item.category in ("keep_prefix", "keep_layout"):
            kept.append(ln)
        elif not inserted_index:
            targets = sorted(
                {x.target for x in items if x.target.startswith("domains/")}
            )
            moved_targets = targets
            kept.append("\n## 按需检索索引（细节不在每轮前缀展开）\n")
            kept.extend(f"- {t}\n" for t in targets)
            inserted_index = True
    del moved_targets
    proposed = "".join(kept)
    diff = "".join(
        difflib.unified_diff(
            lines,
            proposed.splitlines(keepends=True),
            fromfile="MEMORY.md (current)",
            tofile="MEMORY.md (proposed dry-run)",
        )
    )
    orig_bytes = len(memory_md.encode("utf-8"))
    prop_bytes = len(proposed.encode("utf-8"))
    return MemoryIndexAdvice(
        items=items,
        proposed_memory_md=proposed,
        unified_diff=diff,
        stats={
            "original_bytes": orig_bytes,
            "proposed_bytes": prop_bytes,
            "saved_bytes": max(0, orig_bytes - prop_bytes),
            "original_lines": len(lines),
            "proposed_lines": len(proposed.splitlines()),
        },
    )
