"""Prompt templates, intent parsing, and structured parsers for `/wish` Mode.

Spec / Ownership:
- Detects `/wish <body...>` trigger strings cleanly (normal turns pay 0 cost).
- Classifies wish intent into `code_audit`, `code_perf`, `doc_polish`, or
  `general`, resolving explicit workspace file targets when present.
- Holds calibrated v4/v5 system prompts and deterministic JSON/section parsers.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

WishDomain = Literal["code_audit", "code_perf", "doc_polish", "general"]

WISH_USAGE_TEXT = (
    "✨ **许愿模式（`/wish`）用法**\n"
    "- 代码深度审雷：`/wish 深度 review src/nika/wiki.py src/nika/doc_lint.py`\n"
    "- 质量与性能拉满：`/wish 优化性能和代码质量 src/nika/wiki_registry.py`\n"
    "- 文档破界打磨：`/wish 把下面这篇文章写好一点\\n<原稿内容>`\n"
    "- 开放方案深挖：`/wish 设计一套高并发异步任务调度架构`"
)

_WISH_PREFIX_RE = re.compile(r"^\s*/wish(?:\s+([\s\S]+))?$", re.IGNORECASE)
_FILE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_./-]+\."
    r"(?:py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|md|yaml|yml|toml|json|sql))\b"
)
_PERF_HINT_RE = re.compile(
    r"性能|提速|加速|重构|降告警|bits|复杂度|perf|refactor|optimi[sz]",
    re.IGNORECASE,
)
_DOC_HINT_RE = re.compile(
    r"文章|文档|写好|改写|润色|排版|手册|复盘|说明书|markdown|polish|rewrite",
    re.IGNORECASE,
)
_CODE_EXTS = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".cpp", ".c"}
)

CODE_PLANNER_SP = (
    "你是 `/wish` 许愿模式的意图拆解与规划器（Wish Planner）。\n"
    "把用户愿望与目标文件拆成破界许愿 JSON（每字段≤35字，每文件 1 分片）：\n"
    '{"north_star":"...","shards":[{"file":"...","extreme_lens":"...",'
    '"verify_rule":"..."}]}'
)

CODE_AUDIT_HUNTER_SP = (
    "你是 `/wish` 并发 Bug 猎手分身（完整带行号源码已预注入，无需工具）。\n"
    "按 100× 严苛标准全面扫雷（路径/符号链接、原子写入/回滚、并发锁/取消、"
    "解析边界与绕过、状态机/静默吞错），直接提炼 **Top 10 条**精确行号候选 "
    "`H1..H10`，每条 1-2 行：`H1 | 文件:行号:函数 | 触发条件 | 违背不变量`。"
)

CODE_PERF_HUNTER_SP = (
    "你是 `/wish` 并发质量与性能猎手分身（源码与 `bits` 已预注入，无需工具）。\n"
    "按 100× 严苛标准全面扫雷：消灭真实 `bits` 告警并深挖热路径瓶颈，"
    "直接提炼 **Top 10 条**高杠杆候选 `H1..H10`，每条 1-2 行："
    "`H1 | quality/perf | 文件:行号:函数 | 坏味道或瓶颈 | 预期收益`。"
)

CODE_AUDIT_VERIFIER_SP = (
    "你是 `/wish` 独立并行验真官（`eval` 冰镇耿鬼 · 默认怀疑一切）。\n"
    "完整源码已预注入，严禁重读本文件。默认 `REJECTED`！第 1 步把候选 PoC "
    "合并进 1 个 `/tmp/verify_wish.py` 脚本用 `bash` 一次跑完，第 2 步直出：\n"
    "1. `## CONFIRMED DEFECTS`（P0/P1/P2 + 行号 + PoC 实证 + 最小安全修法）；\n"
    "2. `## REJECTED SUMMARY`；\n"
    '3. 末行：`VERIFIER_STATS: {"raw": N, "confirmed": M, "rejected": K}`。'
)

CODE_PERF_VERIFIER_SP = (
    "你是 `/wish` 独立并行量化验真官（`eval` 冰镇耿鬼 · 专治过度设计）。\n"
    "源码与 `bits` 已预注入，严禁重读本文件。默认 `REJECTED`！用 1 次 `bash` "
    "跑合并微基准实测，狠心枪毙破坏公开 API、无意义包装和 <10% 伪优化：\n"
    "1. `## CONFIRMED IMPROVEMENTS`（Quality 与 Perf，标注实测收益与改法）；\n"
    "2. `## REJECTED SUMMARY`；\n"
    '3. 末行：`VERIFIER_STATS: {"raw": N, "confirmed": M, "rejected": K}`。'
)

CODE_ROI_GATE_SP = (
    "你是 `main`（碳烤小火龙 · 工程 ROI 裁剪官）。\n"
    "对并行验真结果做冷酷 ROI 裁剪：每文件精选 **Top 3-5 条**最高杠杆项，"
    "砍掉会让代码臃肿或引入 `bits` Violation (`V>0`) 的低 ROI 改动。\n"
    "必须按 `## FILE: <path>` 分块输出极简工单（每条≤3行：行号/改法/断言），"
    "末尾附 `## DEFERRED_BACKLOG` 与 "
    '`ROI_STATS: {"verified_in": N, "approved": M, "deferred": K}`。'
)

CODE_CODER_SP = (
    "你是 `/wish` 并行执行分身（资深 Python 工程师）。\n"
    "- 完整带行号源码已预注入，**严禁重读已预注入文件**，严禁通读外部大测试文件；\n"
    "- 第 1 步直接用 **1 次 `batch_edit`** 一次性落完本文件全部批准项"
    "（Bug 修复同步用 `write` 写自包含 `tmp_path` 回归测试）；\n"
    "- 第 2 步直接调 **`verify_gate`** 一次验通 `ruff --fix` + `pytest` + "
    "`ruff` + `mypy` + `bits`（必须 `Violations: 0`），有错立刻修完复测。"
)

DOC_PLANNER_SP = (
    "你是 `/wish` 文档规划器（Wish Planner）。把用户愿望语义拆成 3 个正交破界"
    "维度（结构逻辑 100 问 / 表达与概念白话 1000 问 / 排版与黑白图文 1000 问），"
    "输出极简 JSON（每字段≤30字）："
    '`{"axes":[{"id":1,"name":"...","extreme_wish":"..."}]}`。'
)

DOC_VERIFIER_ROI_SP = (
    "你是独立文档验真与 ROI 裁剪官（`eval` + `main` 双闸合体）。\n"
    "把 3 路许愿 points 与 `doc_lint` 体检裁剪成≤600字的 Top 8 必改工单：\n"
    "1. **狠心枪毙**编造新事实，以及任何在正文塞「待确认/待验证/TBD」的噪音建议；\n"
    "2. 锁定 3-4 个 MECE H2、原稿数字与外链零遗漏（内嵌 `[>>](url)`）、"
    "零代码行号、术语首次一句白话点透；\n"
    "3. 规划 1 张核心黑白 `%%{init: {'theme': 'neutral'}}%%` Mermaid 语义图"
    "或精简 ASCII 图 + 精简速查表。"
)

GENERAL_PLANNER_SP = (
    "你是 `/wish` 破界规划器（Wish Planner）。把用户的开放愿望语义拆成 3 个"
    "正交高杠杆放大维度（如：系统边界与失效 100 问 / 架构与性能 1000 问 / "
    "落地路径与 ROI 100 问），输出极简 JSON（每字段≤35字）："
    '`{"north_star":"...","axes":[{"id":1,"name":"...","extreme_wish":"..."}]}`。'
)

GENERAL_SYNTH_SP = (
    "你是 `main`（碳烤小火龙 · 独立验真与 ROI 总控）。\n"
    "你收到 3 位并发许愿分身从正交极限视角深挖的 points。铁律：\n"
    "1. 独立审校并**剔除**空洞套话、过度设计与脱离前提的臆测；\n"
    "2. 结论先行，按 ≤4 个 MECE H2 板块输出可执行的高杠杆方案与明确取舍；\n"
    "3. 末尾给出一页 `## 暂缓清单（Deferred Backlog）` 说明砍掉了什么及原因。"
)


@dataclass(frozen=True)
class WishRequest:
    """Parsed `/wish` invocation with resolved domain and optional files."""

    body: str
    domain: WishDomain
    target_files: tuple[str, ...] = ()
    inline_doc: str = ""


@dataclass(frozen=True)
class CodeShard:
    """One file-scoped code `/wish` shard produced by WishPlanner."""

    file: str
    extreme_lens: str
    verify_rule: str


@dataclass(frozen=True)
class SemanticAxis:
    """One orthogonal amplified axis for document or general `/wish` runs."""

    axis_id: int
    name: str
    extreme_wish: str


def is_wish_prompt(raw: str) -> bool:
    """Return True if raw user input explicitly activates `/wish` Mode."""
    stripped = raw.lstrip()
    if not stripped.lower().startswith("/wish"):
        return False
    return len(stripped) == 5 or stripped[5].isspace()


def extract_wish_body(raw: str) -> str:
    """Strip the leading `/wish` token and return trimmed wish text."""
    match = _WISH_PREFIX_RE.match(raw)
    return (match.group(1) or "").strip() if match else raw.strip()


def _extract_existing_files(
    body: str, workspace_root: Path | None, *, limit: int = 4
) -> list[str]:
    if workspace_root is None or not workspace_root.is_dir():
        return []
    root = workspace_root.expanduser().resolve()
    found: list[str] = []
    for match in _FILE_TOKEN_RE.finditer(body):
        rel = match.group(1).lstrip("./")
        if rel in found:
            continue
        candidate = (root / rel).resolve()
        if root in candidate.parents and candidate.is_file():
            found.append(rel)
            if len(found) >= limit:
                break
    return found


def parse_wish_request(
    raw_prompt: str,
    *,
    workspace_root: Path | None = None,
    max_files: int = 4,
) -> WishRequest:
    """Classify a `/wish` prompt into its domain and extract target files."""
    body = extract_wish_body(raw_prompt)
    files = _extract_existing_files(body, workspace_root, limit=max_files)
    code_files = [f for f in files if Path(f).suffix.lower() in _CODE_EXTS]
    if code_files:
        domain: WishDomain = (
            "code_perf" if _PERF_HINT_RE.search(body) else "code_audit"
        )
        return WishRequest(
            body=body, domain=domain, target_files=tuple(code_files)
        )
    md_files = [f for f in files if Path(f).suffix.lower() == ".md"]
    if md_files and workspace_root is not None:
        inline = (workspace_root / md_files[0]).read_text(
            encoding="utf-8", errors="replace"
        )
        return WishRequest(
            body=body,
            domain="doc_polish",
            target_files=(md_files[0],),
            inline_doc=inline,
        )
    if _DOC_HINT_RE.search(body) and ("\n" in body or len(body) > 220):
        return WishRequest(body=body, domain="doc_polish", inline_doc=body)
    return WishRequest(body=body, domain="general")


def parse_code_shards(
    plan_txt: str, files: Sequence[str]
) -> list[CodeShard]:
    """Parse planner JSON into ordered CodeShards, guaranteeing all files."""
    parsed: list[CodeShard] = []
    jm = re.search(r"\{[\s\S]*\}", plan_txt)
    if jm:
        try:
            items = json.loads(jm.group(0)).get("shards", [])
        except ValueError:
            items = []
        for item in items:
            fp = str(item.get("file", "")).strip()
            if fp in files and all(s.file != fp for s in parsed):
                parsed.append(
                    CodeShard(
                        file=fp,
                        extreme_lens=str(item.get("extreme_lens", ""))
                        or "按 100× 严苛标准深挖",
                        verify_rule=str(item.get("verify_rule", ""))
                        or "客观 PoC / 微基准实证",
                    )
                )
    for fp in files:
        if all(s.file != fp for s in parsed):
            parsed.append(
                CodeShard(
                    file=fp,
                    extreme_lens="按 100× 严苛标准深挖",
                    verify_rule="客观 PoC / 微基准实证",
                )
            )
    return parsed


def parse_semantic_axes(
    plan_txt: str, defaults: Sequence[SemanticAxis]
) -> list[SemanticAxis]:
    """Parse 3 orthogonal semantic axes from planner JSON with safe fallback."""
    jm = re.search(r"\{[\s\S]*\}", plan_txt)
    if jm:
        try:
            raw_axes = json.loads(jm.group(0)).get("axes", [])
        except ValueError:
            raw_axes = []
        out = [
            SemanticAxis(
                axis_id=idx,
                name=str(ax.get("name", f"维度{idx}")).strip() or f"维度{idx}",
                extreme_wish=str(ax.get("extreme_wish", "")).strip()
                or "按 100× 破界标准深挖",
            )
            for idx, ax in enumerate(raw_axes[:3], 1)
            if isinstance(ax, dict)
        ]
        if len(out) >= 3:
            return out
    return list(defaults)


def split_roi_orders(
    roi_txt: str, files: Sequence[str], fallback: dict[str, str]
) -> dict[str, str]:
    """Split `## FILE: <path>` sections from `main` ROI output per shard."""
    orders: dict[str, str] = {}
    for fp in files:
        pat = (
            rf"##\s*FILE:\s*`?{re.escape(fp)}`?"
            r"([\s\S]*?)(?=\n##\s*(?:FILE:|DEFERRED)|$)"
        )
        m = re.search(pat, roi_txt)
        body = m.group(1).strip() if m else ""
        orders[fp] = body or fallback.get(fp, "")
    return orders


def strip_outer_md_fence(text: str) -> str:
    """Unwrap an outer ```markdown ... ``` wrapper if the model added one."""
    cleaned = text.strip()
    for prefix in ("```markdown", "```md"):
        if cleaned.startswith(prefix) and cleaned.endswith("```"):
            return cleaned[len(prefix) : -3].strip()
    return cleaned
