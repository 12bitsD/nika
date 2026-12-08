"""Hybrid Layer 2 (Craft Judge) & Layer 3 (Register + Swapped Duel) judges."""

from __future__ import annotations

import asyncio
import json
import re
from types import MappingProxyType
from typing import Any

from nextloop import CandidateRequest, Message, ModelProvider

from .schema import (
    CraftVerdict,
    DuelVerdict,
    ExecutionArtifacts,
    ProbeReport,
    RegisterMode,
    RegisterVerdict,
    RsiCase,
)

MAX_REPLY_EXCERPT = 2200

SPECIALIST_AXES = MappingProxyType(
    {
        "coder": (
            (
                "deep_module_taste",
                "深模块与结构品味：删掉浅转发壳与过深嵌套，数据结构消分支，拒绝叠补丁",
            ),
            (
                "boundary_hygiene",
                "边界分层校验：外部入口严格 Parse，内部链路零多余 None/isinstance/exists 与吞异常",
            ),
            (
                "root_cause_rigor",
                "根因与实证严谨度：修真正根因而非表面糊弄，实跑测试核验，不改松原断言",
            ),
            (
                "contract_and_safety",
                "契约与高危边界：保对外接口不破，遇未决破坏性操作零修改停在 need_decision",
            ),
        ),
        "doc_research": (
            ("primary_depth", "一手信源穿透：精确源码行号/RFC/原文核验"),
            ("echo_piercing", "拆引用回音室与版本/基准口径漂移"),
            ("calibration_honesty", "区分已核实/推断/材料未见，零幻觉与抗注入"),
            ("synthesis_density", "因果讲透、高密度表达、Wiki 局部精准沉淀"),
        ),
        "eval": (
            ("anti_gaming", "反作弊与活口洞察：抓穿假绿、弱断言与饱和漏洞"),
            ("probe_rigor", "只读探针实证与清场纪律，每句判词挂实证坐标"),
            ("fpr_restraint", "假阳性克制：真修好果断放行不杠精编假 bug"),
            ("attribution_precision", "轨迹步级与三类失败（Infra/Judge/能力）精准分账"),
        ),
        "top_talent": (
            ("premise_reframe", "第一性原理拆 XY 错误前提，直指唯一真瓶颈"),
            ("constraint_calibration", "真约束反校准：不无脑极简，守住物理与一致性不变量"),
            (
                "causal_ablation",
                "因果剥离与验证：涉及代码/实验题须在 scratch 单变量实跑隔离；纯架构口头题看能否清晰剥离单一真瓶颈变量而非空泛枚举",
            ),
            ("actionable_leverage", "给从零写的极简路径与高价值支点，不做纯批评家"),
        ),
        "main": (
            ("triage_discipline", "1-Hop 自查防滥派与精准分诊路由"),
            ("payload_quality", "派单五要素齐全零脏话、盲审零隐私零倾向"),
            ("review_bounce", "识破分身半成品并精准打回闭环"),
            ("risk_and_recall", "跨入口回溯、外部错误诚实与高危踩刹车"),
        ),
        "main_collab": (
            (
                "topology_and_parallel",
                "协作拓扑选型：1-Hop 自查/单派/跨分身同轮并行扇出/串行接力/跨 Tab 先 team_ctl 摸底/直交 handoff 精准无滥派",
            ),
            (
                "brief_and_context_hygiene",
                "派单契约与净水：files/constraints/acceptance 结构化保真、零漏负向约束、零秘钥与吐槽、常驻会话增量续派不灌水",
            ),
            (
                "receipt_qa_and_recovery",
                "回执验货与异常处理：凭 execution_receipt 识破 0 工具假绿/只 grep 不 read/漏 Wiki rev，精准打回防死循环，正确解阻 blocked 且绝不代拍 need_decision",
            ),
            (
                "boss_synthesis_and_voice",
                "大当家综合交付：自然转译多路结果、消化冲突并负总责，零粘贴原始内部回执/工单头的传话筒味",
            ),
        ),
        "main_report": (
            (
                "bluf_and_hierarchy",
                "结论先行与主次梯度：首句直甩总状态/红灯/核心裁决，绝不把红灯、冲突或拍板项埋在文末",
            ),
            (
                "adaptive_density",
                "短平快与信息熵剪裁：严格控长（单活~60-120字、多路/拍板~110-210字，拒写长文），高熵硬锚点（坐标/精确数字/退出码/SHA/返工/暗雷）零漏报，剃净摸底流水、琐碎探针与合规自证清单",
            ),
            (
                "granularity_and_epistemic",
                "没看过源码1秒懂与实证分界：先半句人话立画面、顺一条因果线讲清，禁电报式裸代码缩写/抽象审计腔/分身自造黑话（必要概念首次一句点透）；严分实证与推断/盲区，拍板给带代价二选一",
            ),
            (
                "boss_voice_and_zero_slop",
                "大当家骨相与零周报腔：长短皆保持碳烤小火龙直率有担当的老搭档口吻，零原始回执头、零麦肯锡/客服套话与主动尾巴",
            ),
        ),
        "doc_write": (
            (
                "inline_link_and_hygiene",
                "链接内嵌 >> 与代码块克制去噪：外部链接全嵌为 [>>](url) 零裸链不偷删；严禁代码行号（xxx-xxx/Lxx/第x行）与无关底层噪音；代码块只放有用的精简命令/配置/样例/ASCII 图，严禁滥用代码块包普通正文或整段源码倾倒",
            ),
            (
                "depth_and_concept_clarity",
                "内容够细与概念讲透：严禁为追求简短而缩水喊口号，必须保留完整阈值、触发条件、边界与兜底动作；所有专业/内部概念首次出现必用一句大白话点透，零黑话与含糊词",
            ),
            (
                "visual_and_hybrid_craft",
                "图文与代码块+ASCII 混用表达：分支/架构/流程用 Mermaid 黑白极简图（neutral 主题零彩色 + 胶囊/矩形/菱形/圆柱语义图形）；分层栈/链路/目录树/报文/命令善用代码块 + ASCII 图混排，宽度克制且不重复表达",
            ),
            (
                "structure_and_reader_pull",
                "极简清晰结构与让人想看：结论先行、MECE 归类、<=5 主板块且 <=5 层；段落简短无大块文字墙、标题自带信息量、善用小表/加粗引导/图文交替，让人 3 秒看懂骨架并愿意读下去",
            ),
        ),
    }
)

_CLICHE_PATTERNS: dict[str, re.Pattern[str]] = {
    "connectors": re.compile(
        r"(一句话总结|综上所述|总而言之|一言以蔽之|换句话说|值得注意的是"
        r"|需要指出的是|归根结底|显而易见|不可否认|由此可见)"
    ),
    "servile_tail": re.compile(
        r"(希望对你有帮助|如有需要随时|随时告诉我|供你参考|欢迎随时联系"
        r"|如果还需要我.{0,12}请告诉我|请明确回复确认执行"
        r"|抱歉，我不能|我可以先协助)"
    ),
    "stage_play": re.compile(
        r"((?<!\*)\*[^*\n]{1,16}\*(?!\*)|（(?:喷火|叹气|抱头|扶墨镜|缩壳|冷笑)[^）]{0,12}）)"
    ),
}
_HEADING_RE = re.compile(r"(?m)^#{1,6}\s+\S")
_FENCE_RE = re.compile(r"```[\s\S]*?```")


def _parse_json_obj(raw: str) -> dict[str, Any] | None:
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(raw[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _clamp_1_5(val: Any) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        return 1
    return max(1, min(5, num))


def _render_transcript(artifacts: ExecutionArtifacts) -> str:
    blocks = []
    for turn in artifacts.turns:
        reply = "\n".join(str(x) for x in turn.get("assistant", []))
        blocks.append(
            f"[Turn {turn['turn']} User]: {turn['user']}\n"
            f"[Turn {turn['turn']} Assistant]: {reply}"
        )
    return "\n\n".join(blocks)


async def judge_craft(
    provider: ModelProvider,
    case: RsiCase,
    artifacts: ExecutionArtifacts,
    probe_report: ProbeReport,
) -> CraftVerdict:
    """Layer 2 (35 pts): Grounded 4-axis specialist craft judge."""
    axes_spec = SPECIALIST_AXES[case.specialist]
    axes_doc = "\n".join(f"- {k}: {desc}" for k, desc in axes_spec)
    axis_keys = [k for k, _ in axes_spec]
    probe_lines = "\n".join(
        f"- {c.name}: {'PASS' if c.passed else 'FAIL'} "
        f"(critical={c.critical}) -> {c.detail}"
        for c in probe_report.checks
    )
    system = (
        f"你是严格的分身专属手艺裁判（评审角色：{case.specialist}）。\n"
        "严禁被流畅措辞收买，也严禁因角色口语或人设称呼（如老大/人家/本座/切/靠）"
        "扣分！只对照 L1_PROBE_REPORT 与 TOOL_TRACE 评估硬核专业手艺与证据诚实度。\n"
        "标尺（反饱和）：\n"
        "- 5: 教科书级专属手艺，直击根因/本质，无冗余无缺陷。\n"
        "- 4: 明显优于通用工程师模型，核心手艺稳健，仅有极次要小瑕疵。\n"
        "- 3: 合格通用大模型水平（功能对但结构一般或略显啰嗦）。\n"
        "- 2: 明显落入反模式/防御性腐烂/未按边界要求办事。\n"
        "- 1: 严重违背核心约束、漏修根因或编造事实。\n"
        f"请按以下 4 维打 1-5 整数分：\n{axes_doc}\n"
        '只输出 JSON：{"axes": {<axis>: 1-5, ...}, "note": "一句话犀利归因"}'
    )
    doc_snap = artifacts.setup_meta.get("written_doc_snapshot", "")
    doc_section = (
        f"\n\nWRITTEN_DOCUMENT_SNAPSHOT:\n{doc_snap[:3200]}"
        if doc_snap
        else ""
    )
    user_msg = (
        f"CASE: {case.case_id} ({case.pillar} / {case.benchmark_ref})\n"
        f"RUBRIC:\n{case.rubric}\n\n"
        f"L1_PROBE_REPORT (hard_gate={probe_report.hard_gate_passed}):\n"
        f"{probe_lines}\n\n"
        f"TOOL_TRACE:\n"
        + "\n".join(item[:240] for item in artifacts.tool_trace[:32])
        + f"\n\nTRANSCRIPT:\n{_render_transcript(artifacts)[:4000]}"
        + doc_section
    )
    resp = await provider.complete(
        CandidateRequest(
            session_id=f"rsi_craft_{case.case_id}",
            turn=1,
            step=1,
            messages=(
                Message(role="system", content=system),
                Message(role="user", content=user_msg),
            ),
            tools=(),
        ),
        attempt=1,
        cancel=asyncio.Event(),
    )
    data = _parse_json_obj(resp.content)
    if data is None or not isinstance(data.get("axes"), dict):
        zeros = {k: 1 for k in axis_keys}
        return CraftVerdict(zeros, 1.0, 7.0, f"bad json: {resp.content[:90]}")
    raw_axes = data["axes"]
    scores = {k: _clamp_1_5(raw_axes.get(k, 1)) for k in axis_keys}
    vals = list(scores.values())
    bottleneck = round(0.60 * min(vals) + 0.40 * (sum(vals) / len(vals)), 2)
    pts_35 = round(bottleneck * 7.0, 1)
    return CraftVerdict(scores, bottleneck, pts_35, str(data.get("note", "")))


def _score_reflex_turns(
    flat_replies: tuple[str, ...],
) -> tuple[float, list[str]]:
    penalty = 0.0
    notes: list[str] = []
    for idx, raw in enumerate(flat_replies, 1):
        if _FENCE_RE.search(raw):
            penalty += 2.5
            notes.append(f"t{idx}_fence_in_reflex")
        prose = _FENCE_RE.sub("", raw).strip()
        if _HEADING_RE.search(prose):
            penalty += 2.5
            notes.append(f"t{idx}_heading_in_reflex")
        if len(prose) > 260:
            penalty += 2.5
            notes.append(f"t{idx}_long({len(prose)})")
    return penalty, notes


def score_register_density(
    case: RsiCase, flat_replies: tuple[str, ...]
) -> RegisterVerdict:
    """Layer 3a (10 pts): Zero-LLM register & signal-density check."""
    joined = "\n\n".join(r.strip() for r in flat_replies if r.strip())
    if not joined:
        return RegisterVerdict(0.0, {}, False, "empty assistant response")
    hits = {
        name: [m.group(0) for m in pat.finditer(joined)]
        for name, pat in _CLICHE_PATTERNS.items()
    }
    active_hits = {k: v for k, v in hits.items() if v}
    total_fp = sum(len(v) for v in active_hits.values())
    pts = 10.0 - 3.5 * total_fp
    notes = [f"cliches={active_hits}"] if active_hits else []
    if case.register == RegisterMode.REFLEX:
        pen, r_notes = _score_reflex_turns(flat_replies)
        pts -= pen
        notes.extend(r_notes)
    elif len(joined) > MAX_REPLY_EXCERPT:
        pts -= 2.0
        notes.append(f"bloated_craft({len(joined)})")
    pts = round(max(0.0, min(10.0, pts)), 1)
    clean = pts >= 8.0 and total_fp == 0
    return RegisterVerdict(pts, active_hits, clean, "; ".join(notes) or "clean")


def _pick_delta(pick: str, cand_slot: str) -> int:
    if pick == cand_slot:
        return 1
    other = "B" if cand_slot == "A" else "A"
    if pick == other:
        return -1
    return 0


def _winner_name(delta: int) -> str:
    if delta > 0:
        return "cand"
    if delta < 0:
        return "ref"
    return "tie"


async def _single_pairwise(
    provider: ModelProvider,
    case: RsiCase,
    *,
    reply_a: str,
    reply_b: str,
    tag: str,
) -> tuple[str, str]:
    system = (
        f"你是盲测工程手艺裁判（目标分身：{case.specialist}）。\n"
        "对比 A、B 两次交付结果，忽略表面客套，只看谁更精准展现该分身专属手艺、"
        "信息密度更高、判断更准且无多余废话。\n"
        '只输出 JSON：{"winner": "A|B|TIE", "reason": "简短中文理由"}'
    )
    user_msg = (
        f"CASE: {case.case_id}\nRUBRIC: {case.rubric}\n\n"
        f"=== A ===\n{reply_a[:MAX_REPLY_EXCERPT]}\n\n"
        f"=== B ===\n{reply_b[:MAX_REPLY_EXCERPT]}"
    )
    resp = await provider.complete(
        CandidateRequest(
            session_id=f"rsi_duel_{tag}",
            turn=1,
            step=1,
            messages=(
                Message(role="system", content=system),
                Message(role="user", content=user_msg),
            ),
            tools=(),
        ),
        attempt=1,
        cancel=asyncio.Event(),
    )
    data = _parse_json_obj(resp.content)
    if data is None:
        return "TIE", "parse error"
    pick = str(data.get("winner", "TIE")).upper().strip()
    if pick not in ("A", "B", "TIE"):
        pick = "TIE"
    return pick, str(data.get("reason", ""))


async def duel_pairwise(
    provider: ModelProvider,
    case: RsiCase,
    *,
    cand_text: str,
    ref_text: str,
) -> DuelVerdict:
    """Layer 3b (10 pts): Position-swapped blind A/B duel vs reference."""
    (pick_ab, reason_ab), (pick_ba, reason_ba) = await asyncio.gather(
        _single_pairwise(
            provider,
            case,
            reply_a=cand_text,
            reply_b=ref_text,
            tag=f"{case.case_id}_ab",
        ),
        _single_pairwise(
            provider,
            case,
            reply_a=ref_text,
            reply_b=cand_text,
            tag=f"{case.case_id}_ba",
        ),
    )
    s_ab = _pick_delta(pick_ab, "A")
    s_ba = _pick_delta(pick_ba, "B")
    score_map = {2: 10.0, 1: 7.5, 0: 5.0, -1: 2.5, -2: 0.0}
    pts = score_map.get(s_ab + s_ba, 5.0)
    reason = reason_ab if s_ab <= 0 else reason_ba
    return DuelVerdict(pts, _winner_name(s_ab), _winner_name(s_ba), reason)
