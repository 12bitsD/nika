"""Top-level `/wish` Mode workflow orchestrator (code, doc, and general)."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from nextloop import ModelProvider

from nika import wish_gates as wg
from nika import wish_harness as wh
from nika import wish_prompts as wp

from .doc_lint import format_doc_lint_notice, lint_document_markdown
from .wish_harness import WishOutcome, WishWorkflowConfig

__all__ = ["WishOutcome", "WishWorkflowConfig", "WishWorkflowRunner"]

_CODE_AUDIT, _PY_EXT, _SHARD_ERR = "code_audit", ".py", "[SHARD_ERROR]"


async def _noop(_line: str) -> None:
    return None


async def _read_many(root: Path, files: Sequence[str]) -> list[str]:
    return list(await asyncio.gather(
        *(asyncio.to_thread(wg.numbered_source, root, f) for f in files)
    ))


def _all_failed(outs: Sequence[str]) -> bool:
    return bool(outs) and all(o.startswith(_SHARD_ERR) for o in outs)


@dataclass
class _CodePipeline:
    ctx: wh.WishRunCtx
    root: Path
    req: wp.WishRequest
    blocks: dict[str, str] = field(default_factory=dict)
    _stem_counts: Counter[str] = field(init=False, repr=False)
    failed_hunters: list[str] = field(default_factory=list, init=False)
    failed_verifiers: list[str] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self._stem_counts = Counter(
            Path(f).stem for f in self.req.target_files
        )

    @property
    def audit(self) -> bool:
        return self.req.domain == _CODE_AUDIT

    @staticmethod
    def _ident(raw: str) -> str:
        return re.sub(r"[^A-Za-z0-9_]+", "_", raw).strip("_") or "mod"

    def _tfile(self, fp: str) -> str:
        p = Path(fp)
        if self._stem_counts[p.stem] > 1:
            tag = self._ident("_".join(p.with_suffix("").parts))
            return f"tests/test_wish_fixes_{tag}.py"
        return f"tests/test_wish_fixes_{self._ident(p.stem)}.py"

    async def _recon(self) -> dict[str, str]:
        t0, fs = time.monotonic(), list(self.req.target_files)
        b_fs = () if self.audit else fs
        srcs, bits = await asyncio.gather(
            _read_many(self.root, fs),
            wg.bits_reports_batch(self.root, b_fs, scope=self.ctx.scope("s6")),
        )
        self.ctx.meter.stage_metrics["0_recon"] = {
            "wall_s": round(time.monotonic() - t0, 2),
            "calls": 0, "in_tok": 0, "out_tok": 0,
        }
        return {
            f: f"{s}\n\n### Current `bits`\n```text\n{bits[f]}\n```"
            if bits.get(f) else s
            for f, s in zip(fs, srcs, strict=True)
        }

    async def _plan_hunt(self) -> tuple[list[wp.WishSlice], list[str]]:
        fs = self.req.target_files
        fmd = "\n".join(f"- `{f}`" for f in fs)
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(
                    self.ctx.say("🎯 `/wish` Stage 1/6：并发侦察与破界规划...")
                )
                recon_t = tg.create_task(self._recon())
                plan_t = tg.create_task(self.ctx.shot(
                    "planner", sp=wp.PROMPTS["code_plan"], stage="1_planner",
                    up=f"用户愿望：{self.req.body}\n目标文件：\n{fmd}",
                ))
        except BaseExceptionGroup as eg:
            if len(eg.exceptions) == 1:
                raise eg.exceptions[0] from None
            raise
        self.blocks, plan = recon_t.result(), plan_t.result()
        defs = [wp.WishSlice(f, "100×深挖", "PoC/微基准") for f in fs]
        shards = wp.parse_json_slices(plan, key="shards", defaults=defs)
        hsp = wp.PROMPTS["code_audit_hunt" if self.audit else "code_perf_hunt"]
        hunts = await self.ctx.step(
            f"✨ `/wish` Stage 2/6：{len(shards)} 路并发破界扫雷...",
            self.ctx.fanout("2_hunters_parallel", [
                self.ctx.shot(
                    f"wk{i}", sp=hsp, tier="low",
                    up=(
                        f"分身#{i} 目标文件 `{s.target}`，排查视角：{s.lens}"
                        f"\n\n{self.blocks[s.target]}"
                    ),
                )
                for i, s in enumerate(shards, 1)
            ]),
        )
        self.failed_hunters = [
            f"`{s.target}`: {h}"
            for s, h in zip(shards, hunts, strict=True)
            if h.startswith(_SHARD_ERR)
        ]
        return shards, hunts

    async def _verify_roi(
        self, shards: Sequence[wp.WishSlice], hunts: Sequence[str]
    ) -> tuple[str, dict[str, str]]:
        fs = self.req.target_files
        vsp = wp.PROMPTS["code_audit_ver" if self.audit else "code_perf_ver"]
        active = [
            (i, s, h)
            for i, (s, h) in enumerate(zip(shards, hunts, strict=True), 1)
            if not h.startswith(_SHARD_ERR)
        ]
        outs = await self.ctx.step(
            f"🔍 `/wish` Stage 3/6：{len(active)} 路并行独立验真...",
            self.ctx.fanout("3_verifiers_parallel", [
                self.ctx.worker(
                    self.root, f"ver{i}", sp=vsp,
                    scope=self.ctx.scope(f"ver{i}"),
                    max_steps=self.ctx.cfg.verifier_steps,
                    prompt=(
                        f"验真官#{i} 目标文件 `{s.target}`，验证方式：{s.rule}\n"
                        f"### 候选\n{h}\n\n{self.blocks[s.target]}"
                    ),
                )
                for i, s, h in active
            ]),
        )
        if _all_failed(outs):
            return "\n".join((*self.failed_hunters, *outs)), {}
        vmap = {
            s.target: out
            for (_, s, _), out in zip(active, outs, strict=True)
        }
        self.failed_verifiers = [
            f"`{fp}`: {out}"
            for fp, out in vmap.items()
            if out.startswith(_SHARD_ERR)
        ]
        blob = "\n\n".join(
            f"### File `{f}`\n{vmap[f]}"
            for f in fs
            if f in vmap and not vmap[f].startswith(_SHARD_ERR)
        )
        roi = await self.ctx.step(
            "✂️ `/wish` Stage 4/6：`main` ROI 裁剪生成极简工单...",
            self.ctx.shot(
                "roi", sp=wp.PROMPTS["code_roi"], stage="4_main_roi_gate",
                up=f"按 `## FILE: <path>` 输出极简工单：\n\n{blob}",
            ),
        )
        return roi, wp.split_roi_orders(roi, fs, vmap)

    async def _shard_coder(self, idx: int, *, fp: str, order: str) -> str:
        want_t, t_rel = self.audit and fp.endswith(_PY_EXT), self._tfile(fp)
        extra = [(self.root / t_rel).resolve()] if want_t else []
        paths = frozenset([(self.root / fp).resolve(), *extra])
        gate_call = (
            f"verify_gate(files=[{fp!r}], test_files=[{t_rel!r}])"
            if want_t else f"verify_gate(files=[{fp!r}])"
        )
        rule = f"并在 `{t_rel}` 补自包含测试；" if want_t else "兼容 API 且 bits V0；"
        up = (
            f"分身#{idx} `{fp}`：第1步1次`batch_edit`，{rule}\n"
            f"第2步调 `{gate_call}`。\n\n### 工单\n{order}\n\n{self.blocks[fp]}"
        )
        return await self.ctx.worker(
            self.root, f"coder{idx}", sp=wp.PROMPTS["code_coder"], prompt=up,
            scope=self.ctx.scope(f"coder{idx}", paths=paths, fb="skip"),
            max_steps=self.ctx.cfg.coder_steps,
        )

    async def _gate_or_polish(
        self,
        files: Sequence[str],
        tests: Sequence[str],
        *,
        allow_polish: bool,
    ) -> wg.GateReport:
        sc = self.ctx.scope("stage6")
        rep = await wg.run_verify_gate_async(
            self.root, files=files, test_files=tests, scope=sc, use_cache=False
        )
        if rep.passed or not allow_polish:
            return rep
        hits = list(dict.fromkeys([
            *files[:4],
            *(t for t in tests if Path(t).name in rep.summary),
        ]))[:6]
        pre = "\n\n".join(await _read_many(self.root, hits))
        ps = frozenset((self.root / f).resolve() for f in (*files, *tests))
        g_call = (
            f"verify_gate(files={list(files)!r}, test_files={list(tests)!r})"
        )
        try:
            await self.ctx.step(
                "🔧 `/wish` Stage 6/6：检测到残错，唤醒 Polish 收口...",
                self.ctx.worker(
                    self.root, "polish", sp=wp.PROMPTS["code_coder"],
                    prompt=(
                        f"修残错并调 `{g_call}`：\n\n{rep.summary}\n\n{pre}"
                    ),
                    scope=self.ctx.scope("polish", paths=ps),
                    max_steps=self.ctx.cfg.polish_steps,
                ),
            )
        except Exception as exc:
            post = await wg.run_verify_gate_async(
                self.root,
                files=files,
                test_files=tests,
                scope=sc,
                use_cache=False,
            )
            err = f"POLISH: {type(exc).__name__}: {exc}"
            if post.passed:
                return wg.GateReport(False, (err,), err)
            return wg.GateReport(
                False, (*post.failures, err), f"{post.summary}\n\n{err}"
            )
        return await wg.run_verify_gate_async(
            self.root, files=files, test_files=tests, scope=sc, use_cache=False
        )

    async def run(self) -> tuple[str, bool]:
        fs = self.req.target_files
        shards, hunts = await self._plan_hunt()
        if _all_failed(hunts):
            err = "\n".join(hunts)
            return f"## ⚠️ `/wish` 全部分片失败\n```text\n{err}\n```", False
        roi, orders = await self._verify_roi(shards, hunts)
        if not orders and roi.lstrip().startswith(_SHARD_ERR):
            return f"## ⚠️ `/wish` 全部分片失败\n```text\n{roi}\n```", False
        if self.ctx.cfg.read_only:
            return (
                "[PLAN_MODE] Plan Mode is active: `/wish` skipped all "
                "implementation shards and test gates (read-only). Approve "
                "a plan or exit Plan Mode to apply changes.\n\n"
                f"### `main` ROI 实施工单（未执行）\n{roi}"
            ), True
        approved = [
            (i, f, orders[f]) for i, f in enumerate(fs, 1) if f in orders
        ]
        coder_outs: list[str] = []
        if approved:
            coder_outs = await self.ctx.step(
                f"🛠️ `/wish` Stage 5/6：{len(approved)} 路并行落地...",
                self.ctx.fanout("5_coders_parallel", [
                    self._shard_coder(i, fp=f, order=order)
                    for i, f, order in approved
                ]),
            )
            if _all_failed(coder_outs):
                err = "\n".join(coder_outs)
                return (
                    f"## ⚠️ `/wish` 全部落地分片失败\n```text\n{err}\n```",
                    False,
                )
        failed_coders = [
            f"`{f}`: {out}"
            for (_, f, _), out in zip(approved, coder_outs, strict=True)
            if out.startswith(_SHARD_ERR)
        ]
        approved_files = [f for _, f, _ in approved]
        gate_files = approved_files or list(fs)
        tests = [
            self._tfile(f) for f in approved_files
            if self.audit and f.endswith(_PY_EXT)
            and (self.root / self._tfile(f)).exists()
        ]
        await self.ctx.say("✅ `/wish` Stage 6/6：执行统一非短路门禁校验...")
        with self.ctx.meter.stage("6_gate_and_polish"):
            gate = await self._gate_or_polish(
                gate_files, tests, allow_polish=bool(approved_files)
            )
        ok = gate.passed and not (
            self.failed_hunters or self.failed_verifiers or failed_coders
        )
        stage_counts: list[str] = []
        notes: list[str] = []
        for label, errs in (
            ("扫雷", self.failed_hunters),
            ("验真", self.failed_verifiers),
            ("落地", failed_coders),
        ):
            if not errs:
                continue
            total = f"/{len(coder_outs)}" if label == "落地" else ""
            stage_counts.append(f"{len(errs)}{total} 个{label}分片失败")
            body = "\n".join(errs)
            notes.append(f"### {label}分片失败\n```text\n{body}\n```")
        if stage_counts:
            badge = f"PARTIAL（{'，'.join(stage_counts)}）"
        elif not gate.passed:
            badge = "PARTIAL（见残余门禁）"
        elif not approved:
            badge = "PASS（全门禁全绿，无批准变更项）"
        else:
            badge = "PASS（全门禁全绿）"
        if not gate.passed:
            notes.append(f"### 残余门禁诊断\n```text\n{gate.summary}\n```")
        tail = "\n\n" + "\n\n".join(notes) if notes else ""
        return (
            f"## ✨ `/wish` 模式执行交付（`{self.req.domain}`）\n"
            f"- **目标文件**：{', '.join(f'`{f}`' for f in fs)}\n"
            f"- **最终门禁**：**{badge}**\n\n### `main` ROI 批准与延后清单\n"
            f"{roi}{tail}"
        ), ok


async def _axes_plan_hunt(ctx: wh.WishRunCtx, req: wp.WishRequest) -> str:
    doc, raw = req.domain == "doc_polish", req.inline_doc or req.body
    total, tag = (4, "doc_plan") if doc else (3, "gen_plan")
    h_base = (
        f"愿望：{req.body[:200]}\n\n--- 原稿 ---\n{raw}"
        if doc else f"用户愿望：{req.body}"
    )
    p_up = f"愿望：{req.body[:200]}\n\n原稿前400字：\n{raw[:400]}" if doc else h_base
    plan = await ctx.step(
        f"🎯 `/wish` Stage 1/{total}：正交破界拆解...",
        ctx.shot(tag, sp=wp.PROMPTS[tag], up=p_up, stage="1_planner"),
    )
    axes = wp.parse_json_slices(
        plan, key="axes", defaults=wp.DOC_AXES if doc else wp.GEN_AXES
    )
    h_sp = "你是`/wish`并发破界分身。严格按文末视角深挖，" + (
        "提炼 Top 6 条可落地改写 points（严禁「待确认/TBD」）。"
        if doc else "提炼 Top 6 条高信噪比、可落地的具体要点（每条≤2行）。"
    )
    outs = await ctx.step(
        f"✨ `/wish` Stage 2/{total}：3 路并发破界深挖...",
        ctx.fanout("2_hunters_parallel", [
            ctx.shot(
                f"ax{i}", sp=h_sp,
                up=f"{h_base}\n\n---\n分身#{i}（{a.target}）目标：{a.lens}",
            )
            for i, a in enumerate(axes, 1)
        ]),
    )
    if _all_failed(outs):
        return ""
    return "\n\n".join(
        f"### 维度 {i}：{a.target}\n{t}"
        for i, (a, t) in enumerate(zip(axes, outs, strict=True), 1)
    )


async def _finish_doc(
    ctx: wh.WishRunCtx, *, raw: str, merged: str
) -> tuple[str, bool]:
    issues = list(lint_document_markdown(raw).issues)
    roi = await ctx.step(
        "✂️ `/wish` Stage 3/4：独立验真 + `main` ROI 裁剪...",
        ctx.shot(
            "doc_roi", sp=wp.PROMPTS["doc_roi"], stage="3_verifier_roi",
            up=f"原稿 doc_lint issues: {issues}\n\n{merged}",
        ),
    )
    docs = (ctx.cfg.doc_research_prompt, ctx.cfg.doc_craft_prompt)
    sp = "\n\n".join(p for p in docs if p) or wp.FALLBACK_DOC_SP
    await ctx.say("✍️ `/wish` Stage 4/4：`doc_research` 执笔重写 + `doc_lint`...")
    with ctx.meter.stage("4_doc_exec"):
        up = (
            "按 ROI 重写最终 Markdown（禁「待确认/TBD」，保留原稿数字外链）：\n\n"
            f"--- ROI ---\n{roi}\n\n--- 原稿 ---\n{raw}"
        )
        doc = wp.strip_outer_md_fence(
            await ctx.shot("doc_exec", sp=sp, up=up, tier="low")
        )
        lint = lint_document_markdown(doc)
        if not doc.strip() or not lint.clean:
            note = format_doc_lint_notice(lint) or "输出为空，请完整重写"
            fix = f"修正以下问题：{note}\n\n{doc or raw}"
            doc = wp.strip_outer_md_fence(
                await ctx.shot("doc_lint_fix", sp=wp.FALLBACK_DOC_SP, up=fix)
            )
            lint = lint_document_markdown(doc)
        return doc or raw, bool(doc.strip()) and lint.clean


class WishWorkflowRunner:
    """Executes `/wish` Mode workflows with tiered thinking & clean teardown."""

    def __init__(
        self, provider: ModelProvider, config: WishWorkflowConfig | None = None
    ) -> None:
        self._provider, self._config = provider, config or WishWorkflowConfig()

    async def _dispatch(
        self, ctx: wh.WishRunCtx, req: wp.WishRequest
    ) -> tuple[str, bool]:
        root = self._config.workspace_root
        if req.domain in (_CODE_AUDIT, "code_perf") and root is not None:
            rr = await asyncio.to_thread(lambda: root.expanduser().resolve())
            return await _CodePipeline(ctx, rr, req).run()
        merged = await _axes_plan_hunt(ctx, req)
        if not merged:
            return "## ⚠️ `/wish` 全部分片失败", False
        if req.domain == "doc_polish":
            return await _finish_doc(
                ctx, raw=req.inline_doc or req.body, merged=merged
            )
        md = await ctx.step(
            "✂️ `/wish` Stage 3/3：独立验真与 `main` ROI 总控收敛...",
            ctx.shot(
                "gen_synth", sp=wp.PROMPTS["gen_synth"], tier="low",
                up=f"原始愿望：{req.body}\n\n### 3 路并发深挖结果\n{merged}",
                stage="3_verify_roi_synth",
            ),
        )
        return md or merged, bool(md.strip())

    async def run(
        self, raw_prompt: str, *, session_id: str,
        cancel: asyncio.Event | None = None,
        emit_progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> WishOutcome:
        t0 = time.monotonic()
        req = await asyncio.to_thread(
            wp.parse_wish_request, raw_prompt,
            workspace_root=self._config.workspace_root,
            max_files=self._config.max_shards,
        )
        if not req.body:
            return WishOutcome(
                wp.WISH_USAGE_TEXT, "general", 0, 0, 0, 0.0, True, {}
            )
        fast_p, owns_f = wh.tier_provider(self._provider, "off")
        low_p, owns_l = wh.tier_provider(self._provider, "low")
        ctx = wh.WishRunCtx(
            self._config, fast_p, low_p, wh.WishMeter(), session_id,
            cancel or asyncio.Event(), emit_progress or _noop,
        )
        try:
            text, ok = await self._dispatch(ctx, req)
        finally:
            with suppress(BaseException):
                await asyncio.shield(asyncio.gather(
                    wh.close_tiered_provider(fast_p, owns_overlay=owns_f),
                    wh.close_tiered_provider(low_p, owns_overlay=owns_l),
                    return_exceptions=True,
                ))
        return ctx.meter.outcome(req, text=text, ok=ok, t0=t0)
