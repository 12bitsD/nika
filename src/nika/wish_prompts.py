"""Prompt templates, intent routing, and structured parsers for `/wish` Mode."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from nika import workspace as ws

WishDomain = Literal["code_audit", "code_perf", "doc_polish", "general"]
WishSlice = tuple[str, str, str]

WISH_USAGE_TEXT = (
    "✨ **许愿模式（`/wish`）用法**\n"
    "- 代码审雷：`/wish 深度 review src/nika/wiki.py src/nika/doc_lint.py`\n"
    "- 质量提速：`/wish 优化性能和代码质量 src/nika/wiki_registry.py`\n"
    "- 文档润色：`/wish 把下面这篇文章写好一点\\n<原稿内容>`\n"
    "- 开放深挖：`/wish 设计一套高并发异步任务调度架构`"
)
_MAX_DOC, _NL = 120_000, "\r\n"
_WISH_RE = re.compile(r"^\s*/wish(?:\s+([\s\S]*))?$", re.I)
_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_./-]+\."
    r"(?:py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|md|yaml|yml|toml|json|sql))\b",
    re.I,
)
_PERF_RE = re.compile(
    r"优化|性能|提速|加速|重构|降告警|bits|复杂度|perf|refactor|optimi[sz]",
    re.I,
)
_DOC_RE = re.compile(
    r"文章|文档|写好|改写|润色|排版|手册|复盘|说明书|markdown|polish|rewrite",
    re.I,
)
CODE_EXTS = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".cpp", ".c"}
)

PROMPTS = MappingProxyType({
    "code_plan": (
        '你是`/wish`规划器，输出破界JSON（每文件1片）：{"north_star":"...",'
        '"shards":[{"file":"...","extreme_lens":"...","verify_rule":"..."}]}'
    ),
    "code_audit_hunt": (
        "你是`/wish` Bug猎手（源码已预注入，禁工具）。按100×扫雷（路径/符号链接/"
        "原子写/锁/取消/解析/吞错），出Top 10：`H1|位置|触发|不变量`。"
    ),
    "code_perf_hunt": (
        "你是`/wish`质量/性能猎手（源码与`bits`已预注入，禁工具）。消`bits`"
        "告警并挖热路径，出Top 10：`H1|quality/perf|位置|瓶颈|收益`。"
    ),
    "code_audit_ver": (
        "你是`/wish`验真官（默认REJECTED，禁重读）。1次`bash`跑合并PoC，"
        "直出`## CONFIRMED DEFECTS`、`## REJECTED SUMMARY`与`VERIFIER_STATS`。"
    ),
    "code_perf_ver": (
        "你是`/wish`量化验真官（默认REJECTED，禁重读）。1次`bash`跑微基准，"
        "毙破API/过度包装/<10%伪优化，出`## CONFIRMED IMPROVEMENTS`与统计。"
    ),
    "code_roi": (
        "你是`main` ROI裁剪官。每文件精选Top 3-5项，砍臃肿或`bits` Violation。"
        "按`## FILE: <path>`出工单，末附`## DEFERRED_BACKLOG`与`ROI_STATS`。"
    ),
    "code_coder": (
        "你是`/wish`并行执行分身（禁重读预注入文件）。按工单用`batch_edit`"
        "一次落完批准项，并按指示调`verify_gate`校验全绿。"
    ),
    "doc_plan": (
        "你是`/wish`文档规划器，拆3个正交维度（结构/表达/排版），输出JSON："
        '`{"axes":[{"id":1,"name":"...","extreme_wish":"..."}]}`。'
    ),
    "doc_roi": (
        "你是文档验真与ROI裁剪官。裁成≤600字Top 8工单：毙编造与「待确认/TBD」；"
        "锁3-4个MECE H2、保留数字与`[>>](url)`外链、零行号、黑白图。"
    ),
    "gen_plan": (
        "你是`/wish`破界规划器，拆3个正交高杠杆放大维度，输出JSON："
        '`{"north_star":"...","axes":[{"id":1,"name":"...","extreme_wish":"..."}]}`。'
    ),
    "gen_synth": (
        "你是`main`独立验真与ROI总控。剔套话与过度设计，结论先行按≤4个MECE H2"
        "输出可执行方案与取舍，末附`## 暂缓清单`。"
    ),
})
DOC_AXES: tuple[WishSlice, ...] = (
    ("结构与逻辑", "挑出结构冗余、超5层与逻辑跳步的100个痛点", ""),
    ("表达与概念白话", "挑出黑话、未点透术语与遗漏数字的1000个痛点", ""),
    ("排版与黑白图文", "挑出文字墙、代码块滥用与缺黑白图表的1000个痛点", ""),
)
GEN_AXES: tuple[WishSlice, ...] = (
    ("边界与失效模式", "挑出100个极端边界、并发/安全隐患", ""),
    ("架构与性能杠杆", "找出1000个吞吐、耗时与成本优化杠杆", ""),
    ("落地路径与取舍", "挑出100个过度设计陷阱与最小闭环路径", ""),
)
FALLBACK_DOC_SP = (
    "你是极简高品味技术文档作者：结论先行、≤5板块、链接内嵌`[>>](url)`、"
    "零行号黑话、黑白`%%{init: {'theme': 'neutral'}}%%` Mermaid语义图。"
)


@dataclass(frozen=True)
class WishRequest:
    """Parsed `/wish` invocation with resolved domain and optional files."""

    body: str
    domain: WishDomain
    target_files: tuple[str, ...] = ()
    inline_doc: str = ""


def is_wish_prompt(raw: str) -> bool:
    """Return True if raw user input explicitly activates `/wish` Mode."""
    return bool(_WISH_RE.match(raw))


def _safe_rel(base: Path, raw: str) -> str | None:
    rel = raw.removeprefix("./")
    if not rel or ".." in Path(rel).parts:
        return None
    p = (base / rel).resolve()
    if base not in p.parents or not p.is_file():
        return None
    rp = p.relative_to(base)
    return None if ".git" in rp.parts else str(rp)


def clean_workspace_files(
    root: Path | None, paths: Sequence[str], *, limit: int = 0
) -> list[str]:
    """Return canonical, deduplicated existing files strictly inside `root`."""
    if root is None or not root.is_dir():
        return []
    base, out = root.expanduser().resolve(), []
    for raw in paths:
        canon = _safe_rel(base, raw)
        if canon and canon not in out:
            out.append(canon)
            if limit and len(out) >= limit:
                break
    return out


def write_text_atomic(target: Path, content: str) -> None:
    """Atomically write UTF-8 text to `target` via sibling temp + replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".wish_", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, target)
    except BaseException:
        with suppress(OSError):
            Path(tmp).unlink()
        raise


def numbered_source(
    root: Path, rel_path: str, *, start: int = 1, max_lines: int = 800
) -> str:
    """Format a workspace file slice with 1-indexed `L<n>:` line numbers."""
    p = ws.resolve_read_path(rel_path, (root,))
    lo, hi, out, total = max(1, start), max(1, start) + max_lines - 1, [], 0
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        for total, line in enumerate(fh, 1):
            if lo <= total <= hi:
                out.append(f"L{total}: {line.rstrip(_NL)}")
            elif total > hi and start > 1:
                break
    body = "\n".join(out)
    if start > 1:
        return body or "(empty)"
    extra = total - max_lines
    tail = f"\n... (truncated {extra} lines)" if extra > 0 else ""
    return f"### File: `{rel_path}` ({total} lines)\n{body}{tail}"


def parse_wish_request(
    raw_prompt: str, *, workspace_root: Path | None = None, max_files: int = 4
) -> WishRequest:
    """Classify a `/wish` prompt into its domain and extract target files."""
    m = _WISH_RE.match(raw_prompt)
    body = (m.group(1) or "").strip() if m else raw_prompt.strip()
    cands = [h.group(1) for h in _FILE_RE.finditer(body)]
    files = clean_workspace_files(workspace_root, cands)
    code = [f for f in files if Path(f).suffix.lower() in CODE_EXTS][:max_files]
    if code:
        dom: WishDomain = "code_perf" if _PERF_RE.search(body) else "code_audit"
        return WishRequest(body, dom, tuple(code))
    mds = [f for f in files if f.lower().endswith(".md")]
    if mds and workspace_root is not None:
        base = workspace_root.expanduser().resolve()
        with (base / mds[0]).open(encoding="utf-8", errors="replace") as fh:
            return WishRequest(body, "doc_polish", (mds[0],), fh.read(_MAX_DOC))
    if _DOC_RE.search(body) and ("\n" in body or len(body) > 220):
        return WishRequest(body, "doc_polish", (), body)
    return WishRequest(body, "general")


def _s(row: dict[str, object], key: str, *, fb: str = "") -> str:
    return str(row.get(key, "")).strip() or fb


def _decode_json_rows(plan_txt: str, key: str) -> list[dict[str, object]]:
    dec, pos = json.JSONDecoder(), 0
    while True:
        idx = plan_txt.find("{", pos)
        if idx < 0:
            return []
        try:
            obj, end = dec.raw_decode(plan_txt, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict) and isinstance(obj.get(key), list):
            return [x for x in obj[key] if isinstance(x, dict)]
        pos = max(idx + 1, end)


def _norm_fp(row: dict[str, object]) -> str:
    return _s(row, "file").strip("` ").removeprefix("./")


def parse_json_slices(
    plan_txt: str, *, key: str, defaults: Sequence[WishSlice]
) -> list[WishSlice]:
    """Parse planner JSON shards or axes with deterministic fallback."""
    rows = _decode_json_rows(plan_txt, key)
    if key == "shards":
        by_f = {
            _norm_fp(x): (
                _norm_fp(x), _s(x, "extreme_lens", fb="100×深挖"),
                _s(x, "verify_rule", fb="PoC/微基准"),
            ) for x in rows
        }
        return [by_f.get(d[0], d) for d in defaults]
    axes = [
        (
            _s(x, "name", fb=f"维度{i}"),
            _s(x, "extreme_wish", fb="100×深挖"),
            "",
        )
        for i, x in enumerate(rows[:3], 1)
    ]
    return axes if len(axes) >= 3 else list(defaults)


def split_roi_orders(
    roi_txt: str, files: Sequence[str], fallback: dict[str, str]
) -> dict[str, str]:
    """Split `## FILE: <path>` sections from `main` ROI output per shard."""
    out: dict[str, str] = {}
    for fp in files:
        pat = (
            rf"(?m)^#{{2,3}}\s*FILE\s*[:：]\s*`?{re.escape(fp)}`?[:：]?"
            r"[ \t]*(?:\r?\n|$)([\s\S]*?)(?=\n#{2,3}\s|\Z)"
        )
        m = re.search(pat, roi_txt)
        out[fp] = (m.group(1).strip() if m else "") or fallback.get(fp, "")
    return out


def strip_outer_md_fence(text: str) -> str:
    """Unwrap an outer ```markdown ... ``` wrapper if the model added one."""
    c = text.strip()
    m = re.match(r"^```(?:markdown|md)[ \t]*\r?\n([\s\S]*)\r?\n?```$", c)
    return m.group(1).strip() if m else c
