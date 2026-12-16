"""Lightweight `/prove` prompt expansion (Arm A prompt-only cadence).

Expands `/prove <task>` into a `[prove_mode]` marker followed by the frozen
`PROVE.md` beat fragment (embedded verbatim so wheel installs need no repo tree)
and the user's task body. No tools, hooks, or DB schema changes in Arm A.
"""

from __future__ import annotations

from pathlib import Path

from nika.contracts import PROVE_USAGE_TEXT, extract_prove_body, is_prove_prompt

PROVE_MODE_MARKER = "[prove_mode] 请按 /prove 验证节拍执行（见下）"

# Byte-identical copy of specialists/_shared/PROVE.md (formal-bench frozen text).
PROVE_BEAT_FRAGMENT = '\n## /prove 验证节拍（按风险分级，严守停机门禁）\n\n当任务涉及「形式化 / 证明链路 / 最简最优 / 状态机 / 并发 / 协议修复」或修改多状态逻辑时，按以下四节拍推进；普通小修按低风险档精简执行。\n\n1. **定界（Scope & Tier）**：先判定爆炸半径——\n   - 高风险（存储事务、权限沙箱、并发异步、核心状态机）：半页纸不变式卡 + 穷举状态/属性验证 + 变异自检；\n   - 中风险（多步工作流、含 LLM 节点、复杂交互）：半页纸不变式卡 + 关键路径反例/属性测试；\n   - 低风险（本地 UI 文案/样式/小修复）与非代码文档：先红后绿单测 + 关键约束检查（如锁区零丢失、定义先于使用），**禁止为小事造几千态 BFS 空转**。\n   开工前用 ≤10 行写清：①证什么、不证什么；②信息在哪一层会丢字段；③≤8 条核心不变式；④「最简/最优」的可测口径（状态数、LOC、操作步数、LLM 调用数）。\n\n2. **证真（Verify on Real Code）**：\n   - 验证必须直接驱动生产纯函数/真实模块，禁止另写一份与生产脱节的玩具模型；\n   - 至少注入 1 个旧 bug 或旁路变异体，确认不变式能抓到它（防恒真证明）；\n   - 所有反例探针必须写成 `assert` 失败测试（先红后绿），禁止只 `print` 后报退出码 0；\n   - 证据严格分三级打标：`[PROVED-DET]`（有界状态穷举/确定性代码性质）、`[TRACE-VERIFIED]`（已发生的真实轨迹核验无绕路）、`[EVAL-EMPIRICAL]`（留出集对照实验）。未运行求解器不得谎称 Z3/TLA+；未拟合权重的经验法则不得包装成「定理已证 ∎」；「最简」是认知/维护成本最低，不等于字数最少。\n\n3. **化简（Minimality & Anti-Accretion）**：\n   - 若发现自己在丢失关键字段的下游层靠嗅探正文、加配额特判「猜回」上游状态，立即停下，把修复点上移到信息完整的层级；\n   - 同一局部修复若打回 ≥2 轮或代码/分支数较初版翻倍，停止叠补丁，回到第 1 节拍重新定界。\n\n4. **停机与透出（Stop & Report）**：满足以下 4 条即交付，不无限循环：\n   - G1：不变式 0 违例且变异体全部被检出；\n   - G2：本轮发现的 bug 全部转成先红后绿的回归测试；\n   - G3：约定范围内无未解决的 P0/P1 问题；\n   - G4：变更规模与风险档匹配，无冗余节点。\n   回执固定用 1~2 行透出：`formal: <状态数/检查项> | <不变式通过数> | <变异击杀数> | unmodeled=<未建模入口或假设>`。\n'


def _default_specialists_root() -> Path:
    return Path(__file__).resolve().parents[3] / "specialists"


def load_prove_fragment(specialists_root: Path | None = None) -> str:
    """Return the frozen /prove beat fragment (works in wheel installs too)."""
    if specialists_root is not None:
        path = specialists_root.expanduser().resolve() / "_shared" / "PROVE.md"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return PROVE_BEAT_FRAGMENT


def expand_prove_prompt(
    raw: str, *, specialists_root: Path | None = None
) -> str:
    """Expand `/prove <task>`; leave all other prompts byte-identical."""
    if not is_prove_prompt(raw):
        return raw
    body = extract_prove_body(raw)
    if not body:
        return PROVE_USAGE_TEXT
    fragment = load_prove_fragment(specialists_root).rstrip("\n")
    return f"{PROVE_MODE_MARKER}\n{fragment}\n\n{body}"
