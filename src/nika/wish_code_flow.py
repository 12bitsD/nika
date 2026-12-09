"""Six-stage code audit and quality/performance `/wish` workflow.

Spec / Ownership:
- Stage 0 zero-LLM recon (line-numbered source + bits baseline).
- Stage 1 fast 1-shot planner -> Stage 2 parallel 1-shot hunters ->
  Stage 3 1:1 parallel PoC/benchmark verifiers -> Stage 4 fast `main` ROI gate
  -> Stage 5 parallel disjoint `batch_edit`/`verify_gate` coders ->
  Stage 6 deterministic `verify_gate` + conditional pre-injected polish.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from nextloop import (
    AgentLoop,
    FinalMessage,
    InMemoryEventStore,
    LoopConfig,
    ModelProvider,
    TurnContext,
)

from .wish_gates import (
    GateReport,
    WishToolScope,
    bits_report_text,
    build_wish_tool_registry,
    numbered_source,
    run_verify_gate,
)
from .wish_harness import (
    OneShotCall,
    SlidingGateContextProvider,
    WishMeter,
    one_shot_complete,
)
from .wish_prompts import (
    CODE_AUDIT_HUNTER_SP,
    CODE_AUDIT_VERIFIER_SP,
    CODE_CODER_SP,
    CODE_PERF_HUNTER_SP,
    CODE_PERF_VERIFIER_SP,
    CODE_PLANNER_SP,
    CODE_ROI_GATE_SP,
    CodeShard,
    WishRequest,
    parse_code_shards,
    split_roi_orders,
)

ProgressEmitter = Callable[[str], Awaitable[None]]

_COMPACT_PROMPT = "保留精确文件路径、行号、缺陷/优化项与最新 verify_gate 结论。"


@dataclass(frozen=True)
class CodeFlowDeps:
    """Injected providers, workspace, and step budgets for code `/wish` runs."""

    root: Path
    fast_provider: ModelProvider
    low_provider: ModelProvider
    meter: WishMeter
    session_id: str
    cancel: asyncio.Event
    emit: ProgressEmitter
    verifier_steps: int = 8
    coder_steps: int = 16
    polish_steps: int = 10


@dataclass(frozen=True)
class _CodeRecon:
    req: WishRequest
    sources: dict[str, str]
    bits_map: dict[str, str]

    @property
    def is_audit(self) -> bool:
        return self.req.domain == "code_audit"

    def bits_section(self, fp: str) -> str:
        rep = self.bits_map.get(fp, "")
        return (
            f"\n\n### Current `bits` Report\n```text\n{rep}\n```" if rep else ""
        )


@dataclass(frozen=True)
class _WorkerRun:
    tag: str
    system_prompt: str
    user_prompt: str
    scope: WishToolScope
    max_steps: int


class _MessageSink:
    def __init__(self) -> None:
        self.parts: list[str] = []

    async def deliver(self, message: FinalMessage) -> None:
        if message.content:
            self.parts.append(message.content)


async def _run_loop_worker(deps: CodeFlowDeps, run: _WorkerRun) -> str:
    if deps.cancel.is_set():
        raise asyncio.CancelledError
    sink = _MessageSink()
    wrapped = SlidingGateContextProvider(deps.low_provider, deps.meter)
    reg = build_wish_tool_registry(deps.root, run.scope)
    ctx = TurnContext(
        session_id=f"{deps.session_id}:{run.tag}",
        initial_input=run.user_prompt,
        config=LoopConfig(
            system_prompt=run.system_prompt,
            compaction_prompt=_COMPACT_PROMPT,
            context_window=256_000,
            output_reserve=8_192,
            max_steps=run.max_steps,
        ),
        store=InMemoryEventStore(),
        provider=wrapped,
        tools=reg,
        delivery=sink,
    )
    await AgentLoop().run(ctx)
    return "\n\n".join(sink.parts).strip()


def _test_path_for(rel_path: str) -> str:
    return f"tests/test_wish_fixes_{Path(rel_path).stem}.py"


async def _stage_plan(
    deps: CodeFlowDeps, req: WishRequest
) -> list[CodeShard]:
    await deps.emit("🎯 `/wish` Stage 1/6：意图拆解与破界 Planning...")
    snap = deps.meter.snapshot()
    file_list = "\n".join(f"- `{fp}`" for fp in req.target_files)
    plan_txt = await one_shot_complete(
        deps.fast_provider,
        OneShotCall(
            f"{deps.session_id}:planner",
            CODE_PLANNER_SP,
            f"用户愿望：{req.body}\n目标文件：\n{file_list}",
        ),
        cancel=deps.cancel,
        meter=deps.meter,
    )
    deps.meter.finish_stage("1_planner", snap)
    return parse_code_shards(plan_txt, req.target_files)


async def _stage_hunt(
    deps: CodeFlowDeps, recon: _CodeRecon, shards: Sequence[CodeShard]
) -> list[str]:
    await deps.emit(f"✨ `/wish` Stage 2/6：{len(shards)} 路并发破界扫雷...")
    snap = deps.meter.snapshot()
    hunt_sp = CODE_AUDIT_HUNTER_SP if recon.is_audit else CODE_PERF_HUNTER_SP

    async def _one(idx: int, sh: CodeShard) -> str:
        prompt = (
            f"并发许愿分身 #{idx}，专攻 `{sh.file}`。\n"
            f"【破界视角】：{sh.extreme_lens}\n"
            f"【验真标准】：{sh.verify_rule}\n\n"
            f"{recon.sources[sh.file]}{recon.bits_section(sh.file)}"
        )
        return await one_shot_complete(
            deps.low_provider,
            OneShotCall(f"{deps.session_id}:wk{idx}", hunt_sp, prompt),
            cancel=deps.cancel,
            meter=deps.meter,
        )

    outs = list(
        await asyncio.gather(*(_one(i, sh) for i, sh in enumerate(shards, 1)))
    )
    deps.meter.finish_stage("2_hunters_parallel", snap)
    return outs


async def _stage_verify(
    deps: CodeFlowDeps,
    recon: _CodeRecon,
    shards: Sequence[CodeShard],
    hunts: Sequence[str],
) -> dict[str, str]:
    await deps.emit(f"🔍 `/wish` Stage 3/6：{len(shards)} 路并行独立验真...")
    snap = deps.meter.snapshot()
    ver_sp = (
        CODE_AUDIT_VERIFIER_SP if recon.is_audit else CODE_PERF_VERIFIER_SP
    )

    async def _one(idx: int, sh: CodeShard, raw_h: str) -> str:
        prompt = (
            f"独立验真官 #{idx}，只负责 `{sh.file}`（源码已预注入，禁重读）。\n"
            f"【验真标准】：{sh.verify_rule}\n### 候选清单\n{raw_h}\n\n"
            f"{recon.sources[sh.file]}{recon.bits_section(sh.file)}"
        )
        run = _WorkerRun(
            tag=f"ver{idx}",
            system_prompt=ver_sp,
            user_prompt=prompt,
            scope=WishToolScope(allow_bash=True, worker_tag=f"ver{idx}"),
            max_steps=deps.verifier_steps,
        )
        return await _run_loop_worker(deps, run)

    pairs = list(zip(shards, hunts, strict=True))
    outs = list(
        await asyncio.gather(
            *(_one(i, sh, raw_h) for i, (sh, raw_h) in enumerate(pairs, 1))
        )
    )
    deps.meter.finish_stage("3_verifiers_parallel", snap)
    return {sh.file: txt for sh, txt in zip(shards, outs, strict=True)}


async def _stage_roi(
    deps: CodeFlowDeps,
    files: Sequence[str],
    ver_by_file: dict[str, str],
) -> tuple[str, dict[str, str]]:
    await deps.emit("✂️ `/wish` Stage 4/6：`main` ROI 裁剪生成极简工单...")
    snap = deps.meter.snapshot()
    ver_blob = "\n\n".join(
        f"### File `{fp}`\n{ver_by_file[fp]}" for fp in files
    )
    roi_txt = await one_shot_complete(
        deps.fast_provider,
        OneShotCall(
            f"{deps.session_id}:roi",
            CODE_ROI_GATE_SP,
            f"请做 ROI 裁剪并按 `## FILE: <path>` 输出极简工单：\n\n{ver_blob}",
        ),
        cancel=deps.cancel,
        meter=deps.meter,
    )
    deps.meter.finish_stage("4_main_roi_gate", snap)
    return roi_txt, split_roi_orders(roi_txt, files, ver_by_file)


async def _stage_parallel_code(
    deps: CodeFlowDeps,
    recon: _CodeRecon,
    orders: dict[str, str],
) -> list[str]:
    files = list(recon.req.target_files)
    await deps.emit(f"🛠️ `/wish` Stage 5/6：{len(files)} 路不相交并行落地...")
    snap = deps.meter.snapshot()
    root = deps.root.expanduser().resolve()

    async def _one(idx: int, fp: str) -> str:
        test_rel = _test_path_for(fp)
        paths = (
            frozenset({(root / fp).resolve(), (root / test_rel).resolve()})
            if recon.is_audit
            else frozenset({(root / fp).resolve()})
        )
        rule = (
            f"并在 `{test_rel}` 补自包含复现测试（原代码 FAIL、修后 PASS）；"
            if recon.is_audit
            else "保持公开 API 兼容、净提速且 `bits Violations: 0`；"
        )
        prompt = (
            f"并行执行分身 #{idx}，仅负责 `{fp}`。\n"
            f"第 1 步用 1 次 `batch_edit` 完成修改，{rule}\n"
            f"第 2 步直接调用 `verify_gate(files=[{fp!r}])` 一次验通全门禁。\n\n"
            f"### `main` ROI 批准工单\n{orders[fp]}\n\n"
            f"{recon.sources[fp]}{recon.bits_section(fp)}"
        )
        scope = WishToolScope(
            allow_write=True,
            allow_bash=True,
            allowed_write_paths=paths,
            worker_tag=f"coder{idx}",
        )
        run = _WorkerRun(
            f"coder{idx}", CODE_CODER_SP, prompt, scope, deps.coder_steps
        )
        return await _run_loop_worker(deps, run)

    await asyncio.gather(*(_one(i, fp) for i, fp in enumerate(files, 1)))
    deps.meter.finish_stage("5_coders_parallel", snap)
    return [
        _test_path_for(fp)
        for fp in files
        if recon.is_audit and (deps.root / _test_path_for(fp)).exists()
    ]


async def _stage_gate_and_polish(
    deps: CodeFlowDeps,
    files: Sequence[str],
    test_files: Sequence[str],
) -> GateReport:
    await deps.emit("✅ `/wish` Stage 6/6：执行统一非短路门禁校验...")
    snap = deps.meter.snapshot()
    report = await asyncio.to_thread(
        run_verify_gate,
        deps.root,
        files=files,
        test_files=test_files,
        worker_tag="stage6",
    )
    if report.passed:
        deps.meter.finish_stage("6_gate_and_polish", snap)
        return report
    await deps.emit("🔧 `/wish` Stage 6/6：检测到残错，唤醒条件 Polish 收口...")
    all_rel = [*files, *test_files]
    offending = [fp for fp in all_rel if Path(fp).name in report.summary]
    pre = "\n\n".join(numbered_source(deps.root, fp) for fp in offending[:4])
    root = deps.root.expanduser().resolve()
    scope = WishToolScope(
        allow_write=True,
        allow_bash=True,
        allowed_write_paths=frozenset((root / fp).resolve() for fp in all_rel),
        worker_tag="polish",
    )
    run = _WorkerRun(
        "polish",
        CODE_CODER_SP,
        "集成门禁检测到以下残错，请用 `batch_edit` 最小改动修干净并调 "
        f"`verify_gate` 复测全绿：\n\n{report.summary}\n\n{pre}",
        scope,
        deps.polish_steps,
    )
    await _run_loop_worker(deps, run)
    final_rep = await asyncio.to_thread(
        run_verify_gate,
        deps.root,
        files=files,
        test_files=test_files,
        worker_tag="stage6_post",
    )
    deps.meter.finish_stage("6_gate_and_polish", snap)
    return final_rep


def _format_code_delivery(
    req: WishRequest, roi_txt: str, gate: GateReport
) -> str:
    badge = "PASS（全门禁全绿）" if gate.passed else "PARTIAL（见残余门禁）"
    files_str = ", ".join(f"`{f}`" for f in req.target_files)
    lines = [
        f"## ✨ `/wish` 模式执行交付（`{req.domain}`）",
        f"- **目标文件**：{files_str}",
        f"- **最终门禁**：**{badge}**",
        "",
        "### `main` ROI 批准与延后清单",
        roi_txt,
    ]
    if not gate.passed:
        lines.extend(["", "### 残余门禁诊断", f"```text\n{gate.summary}\n```"])
    return "\n".join(lines)


async def run_code_wish(
    deps: CodeFlowDeps, req: WishRequest
) -> tuple[str, bool]:
    """Execute the complete 6-stage code `/wish` pipeline."""
    files = list(req.target_files)
    s0 = deps.meter.snapshot()
    recon = _CodeRecon(
        req=req,
        sources={fp: numbered_source(deps.root, fp) for fp in files},
        bits_map=(
            {fp: bits_report_text(deps.root, fp) for fp in files}
            if req.domain == "code_perf"
            else {}
        ),
    )
    deps.meter.finish_stage("0_recon", s0)
    shards = await _stage_plan(deps, req)
    hunts = await _stage_hunt(deps, recon, shards)
    ver_by_file = await _stage_verify(deps, recon, shards, hunts)
    roi_txt, orders = await _stage_roi(deps, files, ver_by_file)
    test_files = await _stage_parallel_code(deps, recon, orders)
    gate = await _stage_gate_and_polish(deps, files, test_files)
    return _format_code_delivery(req, roi_txt, gate), gate.passed
