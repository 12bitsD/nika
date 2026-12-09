"""Top-level `/wish` Mode workflow orchestrator (code, doc, and general).

Spec / Ownership:
- Activates ONLY on explicit `/wish ...` turns (zero overhead in normal chats).
- Spawns ephemeral WishHunters + parallel Verifiers + `main` ROI Gate with
  Adaptive Reasoning-Tiering (`off` for planning/triage, `low` for hunting &
  execution) and always closes ephemeral provider overlays on completion.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import ModelProvider

from .doc_lint import lint_document_markdown
from .wish_code_flow import CodeFlowDeps, ProgressEmitter, run_code_wish
from .wish_harness import (
    OneShotCall,
    WishMeter,
    close_tiered_provider,
    one_shot_complete,
    tier_provider,
)
from .wish_prompts import (
    DOC_PLANNER_SP,
    DOC_VERIFIER_ROI_SP,
    GENERAL_PLANNER_SP,
    GENERAL_SYNTH_SP,
    WISH_USAGE_TEXT,
    SemanticAxis,
    WishDomain,
    WishRequest,
    parse_semantic_axes,
    parse_wish_request,
    strip_outer_md_fence,
)

_DEFAULT_DOC_AXES = (
    SemanticAxis(1, "结构与逻辑", "挑出结构冗余、超5层与逻辑跳步的100个痛点"),
    SemanticAxis(2, "表达与概念白话", "挑出黑话、未点透术语与遗漏数字的1000个痛点"),
    SemanticAxis(3, "排版与黑白图文", "挑出文字墙、代码块滥用与缺黑白图表的1000个痛点"),
)

_DEFAULT_GENERAL_AXES = (
    SemanticAxis(1, "边界与失效模式", "冲着挑出100个极端边界、并发/安全隐患深挖"),
    SemanticAxis(2, "架构与性能杠杆", "冲着找出1000个吞吐、耗时与成本优化杠杆深挖"),
    SemanticAxis(3, "落地路径与取舍", "冲着挑出100个过度设计陷阱与最小闭环路径深挖"),
)


@dataclass(frozen=True)
class WishWorkflowConfig:
    """Configuration for one `/wish` Mode workflow execution."""

    workspace_root: Path | None = None
    doc_craft_prompt: str = ""
    doc_research_prompt: str = ""
    max_shards: int = 4
    verifier_steps: int = 8
    coder_steps: int = 16
    polish_steps: int = 10


@dataclass(frozen=True)
class WishOutcome:
    """Final user-facing report and telemetry produced by `/wish` Mode."""

    final_text: str
    domain: WishDomain
    calls: int
    input_tokens: int
    output_tokens: int
    wall_seconds: float
    gate_passed: bool
    stage_metrics: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class _WishRunCtx:
    fast_provider: ModelProvider
    low_provider: ModelProvider
    meter: WishMeter
    session_id: str
    cancel: asyncio.Event
    emit: ProgressEmitter


async def _noop_progress(_line: str) -> None:
    return None


def _doc_executor_system(cfg: WishWorkflowConfig) -> str:
    parts = [p for p in (cfg.doc_research_prompt, cfg.doc_craft_prompt) if p]
    if parts:
        return "\n\n".join(parts)
    return (
        "你是极简高品味技术文档作者：结论先行、≤5 板块且 ≤5 层、链接内嵌 "
        "`[>>](url)`、零代码行号与黑话、术语首次一句白话点透、图表用黑白 "
        "`%%{init: {'theme': 'neutral'}}%%` Mermaid 语义图。"
    )


async def _hunt_axes(
    ctx: _WishRunCtx,
    axes: list[SemanticAxis],
    *,
    user_payload: str,
    rule_line: str,
) -> str:
    async def _one(ax: SemanticAxis) -> str:
        sp = (
            f"你是 `/wish` 并发许愿分身 #{ax.axis_id}（专攻：{ax.name}）。\n"
            f"【破界目标】：{ax.extreme_wish}\n{rule_line}"
        )
        return await one_shot_complete(
            ctx.fast_provider,
            OneShotCall(f"{ctx.session_id}:ax{ax.axis_id}", sp, user_payload),
            cancel=ctx.cancel,
            meter=ctx.meter,
        )

    outs = list(await asyncio.gather(*(_one(ax) for ax in axes)))
    return "\n\n".join(
        f"### 维度 {ax.axis_id}：{ax.name}\n{txt}"
        for ax, txt in zip(axes, outs, strict=True)
    )


async def _rewrite_and_lint_doc(
    cfg: WishWorkflowConfig,
    ctx: _WishRunCtx,
    *,
    raw_doc: str,
    roi_plan: str,
) -> tuple[str, bool]:
    await ctx.emit("✍️ `/wish` Stage 4/4：`doc_research` 执笔重写 + `doc_lint`...")
    snap = ctx.meter.snapshot()
    exec_sp = _doc_executor_system(cfg)
    doc = strip_outer_md_fence(
        await one_shot_complete(
            ctx.low_provider,
            OneShotCall(
                f"{ctx.session_id}:doc_exec",
                exec_sp,
                "严格按已验真 ROI 工单重写为最终 Markdown（严禁出现「待确认/"
                "待验证/TBD」占位噪音，忠实保留原稿数字与链接）：\n\n"
                f"--- ROI 工单 ---\n{roi_plan}\n\n--- 原稿 ---\n{raw_doc}",
            ),
            cancel=ctx.cancel,
            meter=ctx.meter,
        )
    )
    lint_after = lint_document_markdown(doc)
    if not lint_after.clean:
        doc = strip_outer_md_fence(
            await one_shot_complete(
                ctx.fast_provider,
                OneShotCall(
                    f"{ctx.session_id}:doc_lint_fix",
                    exec_sp,
                    f"修正 `[doc_lint]` 告警 {list(lint_after.issues)} "
                    f"并输出完整修正稿：\n\n{doc}",
                ),
                cancel=ctx.cancel,
                meter=ctx.meter,
            )
        )
        lint_after = lint_document_markdown(doc)
    ctx.meter.finish_stage("4_doc_exec", snap)
    return doc, lint_after.clean


async def _run_doc_wish(
    cfg: WishWorkflowConfig, req: WishRequest, ctx: _WishRunCtx
) -> tuple[str, bool]:
    raw_doc = req.inline_doc or req.body
    await ctx.emit("🎯 `/wish` Stage 1/4：拆解文档三路破界视角...")
    s1 = ctx.meter.snapshot()
    plan_txt = await one_shot_complete(
        ctx.fast_provider,
        OneShotCall(
            f"{ctx.session_id}:doc_plan",
            DOC_PLANNER_SP,
            f"愿望：{req.body[:200]}\n\n原稿前400字：\n{raw_doc[:400]}",
        ),
        cancel=ctx.cancel,
        meter=ctx.meter,
    )
    ctx.meter.finish_stage("1_planner", s1)
    axes = parse_semantic_axes(plan_txt, _DEFAULT_DOC_AXES)

    await ctx.emit("✨ `/wish` Stage 2/4：3 路并发文档许愿扫雷...")
    s2 = ctx.meter.snapshot()
    merged = await _hunt_axes(
        ctx,
        axes,
        user_payload=f"愿望：{req.body[:200]}\n\n--- 原稿 ---\n{raw_doc}",
        rule_line=(
            "直接提炼 Top 6 条仅靠改写原稿即可落地的 points（每条≤1行，"
            "严禁建议在正文塞「待确认/TBD」占位词）。"
        ),
    )
    ctx.meter.finish_stage("2_hunters_parallel", s2)

    await ctx.emit("✂️ `/wish` Stage 3/4：独立验真 + `main` ROI 裁剪...")
    s3 = ctx.meter.snapshot()
    raw_lint = lint_document_markdown(raw_doc)
    roi_plan = await one_shot_complete(
        ctx.fast_provider,
        OneShotCall(
            f"{ctx.session_id}:doc_roi",
            DOC_VERIFIER_ROI_SP,
            f"原稿 doc_lint issues: {list(raw_lint.issues)}\n\n{merged}",
        ),
        cancel=ctx.cancel,
        meter=ctx.meter,
    )
    ctx.meter.finish_stage("3_verifier_roi", s3)
    return await _rewrite_and_lint_doc(
        cfg, ctx, raw_doc=raw_doc, roi_plan=roi_plan
    )


async def _run_general_wish(
    req: WishRequest, ctx: _WishRunCtx
) -> tuple[str, bool]:
    await ctx.emit("🎯 `/wish` Stage 1/3：语义放大与正交拆解...")
    s1 = ctx.meter.snapshot()
    plan_txt = await one_shot_complete(
        ctx.fast_provider,
        OneShotCall(
            f"{ctx.session_id}:gen_plan", GENERAL_PLANNER_SP, f"用户愿望：{req.body}"
        ),
        cancel=ctx.cancel,
        meter=ctx.meter,
    )
    ctx.meter.finish_stage("1_planner", s1)
    axes = parse_semantic_axes(plan_txt, _DEFAULT_GENERAL_AXES)

    await ctx.emit("✨ `/wish` Stage 2/3：3 路并发许愿分身破界深挖...")
    s2 = ctx.meter.snapshot()
    merged = await _hunt_axes(
        ctx,
        axes,
        user_payload=f"用户愿望：{req.body}",
        rule_line="直接提炼 Top 6 条高信噪比、可落地的具体要点（每条≤2行）。",
    )
    ctx.meter.finish_stage("2_hunters_parallel", s2)

    await ctx.emit("✂️ `/wish` Stage 3/3：独立验真与 `main` ROI 总控收敛...")
    s3 = ctx.meter.snapshot()
    final_md = await one_shot_complete(
        ctx.low_provider,
        OneShotCall(
            f"{ctx.session_id}:gen_synth",
            GENERAL_SYNTH_SP,
            f"原始愿望：{req.body}\n\n### 3 路并发深挖结果\n{merged}",
        ),
        cancel=ctx.cancel,
        meter=ctx.meter,
    )
    ctx.meter.finish_stage("3_verify_roi_synth", s3)
    return final_md, True


def _format_footer(meter: WishMeter, wall_s: float, domain: WishDomain) -> str:
    tok_k = round((meter.input_tokens + meter.output_tokens) / 1000.0, 1)
    return (
        f"\n\n---\n_✨ `/wish` (`{domain}`) · "
        f"{meter.calls} calls · {tok_k}k tok · {wall_s}s_"
    )


class WishWorkflowRunner:
    """Executes `/wish` Mode workflows with tiered thinking & clean teardown."""

    def __init__(
        self,
        provider: ModelProvider,
        config: WishWorkflowConfig | None = None,
    ) -> None:
        self._provider = provider
        self._config = config or WishWorkflowConfig()

    async def run(
        self,
        raw_prompt: str,
        *,
        session_id: str,
        cancel: asyncio.Event | None = None,
        emit_progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> WishOutcome:
        t0 = time.monotonic()
        req = parse_wish_request(
            raw_prompt,
            workspace_root=self._config.workspace_root,
            max_files=self._config.max_shards,
        )
        if not req.body:
            return WishOutcome(
                WISH_USAGE_TEXT, "general", 0, 0, 0, 0.0, True, {}
            )
        fast_p, owns_fast = tier_provider(self._provider, "off")
        low_p, owns_low = tier_provider(self._provider, "low")
        ctx = _WishRunCtx(
            fast_provider=fast_p,
            low_provider=low_p,
            meter=WishMeter(),
            session_id=session_id,
            cancel=cancel or asyncio.Event(),
            emit=emit_progress or _noop_progress,
        )
        try:
            text, ok = await self._dispatch(req, ctx)
        finally:
            await close_tiered_provider(fast_p, owns_overlay=owns_fast)
            await close_tiered_provider(low_p, owns_overlay=owns_low)
        wall_s = round(time.monotonic() - t0, 1)
        return WishOutcome(
            final_text=text + _format_footer(ctx.meter, wall_s, req.domain),
            domain=req.domain,
            calls=ctx.meter.calls,
            input_tokens=ctx.meter.input_tokens,
            output_tokens=ctx.meter.output_tokens,
            wall_seconds=wall_s,
            gate_passed=ok,
            stage_metrics=ctx.meter.stage_metrics,
        )

    async def _dispatch(
        self, req: WishRequest, ctx: _WishRunCtx
    ) -> tuple[str, bool]:
        if req.domain in ("code_audit", "code_perf") and (
            self._config.workspace_root is not None
        ):
            deps = CodeFlowDeps(
                root=self._config.workspace_root,
                fast_provider=ctx.fast_provider,
                low_provider=ctx.low_provider,
                meter=ctx.meter,
                session_id=ctx.session_id,
                cancel=ctx.cancel,
                emit=ctx.emit,
                verifier_steps=self._config.verifier_steps,
                coder_steps=self._config.coder_steps,
                polish_steps=self._config.polish_steps,
            )
            return await run_code_wish(deps, req)
        if req.domain == "doc_polish":
            return await _run_doc_wish(self._config, req, ctx)
        return await _run_general_wish(req, ctx)
