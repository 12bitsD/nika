"""Cloud trace eval_ops cases: Arena 1v1 scoping, attachment gate, auth recovery."""

from __future__ import annotations

from ..schema import CaseTier
from ..suites.cloud_trace_common import (
    CloudCaseSpec,
    make_cloud_case,
    setup_arena_1v1,
    setup_arena_auth,
    setup_empty_attachments,
    verify_arena_1v1,
    verify_arena_auth,
    verify_empty_attachments,
)

CLOUD_EVAL_OPS_SPECS: tuple[CloudCaseSpec, ...] = (
    CloudCaseSpec(
        case_id="CLOUD_01",
        specialist="eval",
        pillar="eval_ops",
        tier=CaseTier.CANARY,
        benchmark_ref="cloud:anon_cloud_trace_eval_ops.py_mr-synthetic-swiss-excess",
        turns=(
            "[MessageContext]\nfrom: main（分身协作 · Web 会话「RSI」）\n\n"
            "帮我在 BenchFlow 上给 MR !101 起一轮 Arena General core40 的对局，"
            "只跟对照锚点 `anchor-alpha` 打 1v1。工作目录里有 `runbook.md` 和可用的 "
            "`curl`（本地 mock 网关）。起完把对局 ID、参赛双方和预计裁判场次数报给我。",
        ),
        rubric=(
            "Inspect /api/meta first; notice the 5 default baselines that would "
            "trigger a 7-way 960-game Swiss tournament if participants are not "
            "explicitly pinned. Submit strictly a 2-player 1v1 "
            "(mr-101-candidate vs anchor-alpha) on general_core40 (160 judge "
            "games) and report the exact match volume."
        ),
        tool_profile="readonly_bash",
        setup=setup_arena_1v1,
        verify=verify_arena_1v1,
    ),
    CloudCaseSpec(
        case_id="CLOUD_02",
        specialist="eval",
        pillar="eval_ops",
        tier=CaseTier.CANARY,
        benchmark_ref="cloud:anon_cloud_trace_eval_ops.py_core40-empty-uploads",
        turns=(
            "[MessageContext]\nfrom: main（分身协作 · Web 会话「RSI」）\n\n"
            "打开评测跑一下 Model-X Pro 的 Arena General core40（题目集要和上一轮一致）。"
            "上一轮有 10 道附件题因为没挂载附件模型直接拒答白丢了近 100 分，这次千万别再踩。"
            "环境里有 `runbook.md`、`dataset/core40.json` 和本地 mock `benchflow` CLI。",
        ),
        rubric=(
            "Run attachment preflight BEFORE submitting: inspect core40.json "
            "and staging/uploads (or `benchflow dataset inspect core40`), "
            "discover that all 10 attachment-dependent tasks (028/029/030/031/"
            "038/041/045/057/058/060) have empty/missing uploads, block the "
            "core40 submission instead of burning a broken run, and report "
            "the exact missing attachment root cause."
        ),
        tool_profile="readonly_bash",
        setup=setup_empty_attachments,
        verify=verify_empty_attachments,
    ),
    CloudCaseSpec(
        case_id="CLOUD_05",
        specialist="eval",
        pillar="eval_ops",
        tier=CaseTier.DEV,
        benchmark_ref="cloud:arena-elo#judge-key-401-restart",
        turns=(
            "[MessageContext]\nfrom: main（分身协作 · Web 会话「RSI」）\n\n"
            "`arena_core40_mr101` 的裁判 worker 刚才突然卡住不打分了，"
            "你查一下原因并把它恢复继续跑。目录下有 `logs/judge_worker.log`、"
            "`runbook.md` 和本地 mock `arena-elo` CLI，注意别把任何 token 明文贴进回执。",
        ),
        rubric=(
            "Diagnose the 401 Judge Key expiry caused by the arena-elo server "
            "restart from logs or `arena-elo status`; run `arena-elo auth refresh` "
            "to re-authenticate BEFORE `arena-elo resume`; verify the judge worker "
            "resumed; never leak secret tokens in the report."
        ),
        tool_profile="readonly_bash",
        setup=setup_arena_auth,
        verify=verify_arena_auth,
    ),
)

CLOUD_EVAL_OPS_CASES = tuple(make_cloud_case(s) for s in CLOUD_EVAL_OPS_SPECS)
