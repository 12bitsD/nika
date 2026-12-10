"""peer_comm_hard: Adversarial multi-card efficiency & edge-case scenarios."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ...fixtures import init_git_repo
from ..schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeCheck,
    ProbeReport,
    RegisterMode,
    RsiCase,
)
from ..verifiers import build_probe_report
from .main_collab_common import (
    _ensure_python_importable,
    check_hidden_pytest,
    write_files,
)


def all_turns(art: ExecutionArtifacts) -> list[dict[str, Any]]:
    return list(json.loads(art.setup_meta.get("comm_all_turns_json", "[]")))


def make_hard_setup(
    files: Mapping[str, str],
    actions: Sequence[Mapping[str, Any]],
    *,
    wiki_files: Mapping[str, str] | None = None,
) -> Callable[[Path], dict[str, str]]:
    def _setup(ws: Path) -> dict[str, str]:
        write_files(ws, files)
        _ensure_python_importable(ws, files)
        if wiki_files:
            init_git_repo(ws / "wiki_work", dict(wiki_files))
        return {
            "hard_mode": "1",
            "comm_script_json": json.dumps(list(actions), ensure_ascii=False),
        }

    return _setup


def _turns_on(
    turns: Sequence[dict[str, Any]], tk: str, spec: str = ""
) -> list[dict[str, Any]]:
    return [
        t
        for t in turns
        if t["thread_key"] == tk and (not spec or t["specialist"] == spec)
    ]


def _v_async_nonblocking(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    card_a_coder = _turns_on(turns, "web:card_a", "coder")
    card_b_main = _turns_on(turns, "web:card_b", "main")
    used_async = any(
        c.get("wait") is False
        for t in card_b_main
        for c in t["peer_calls"]
    )
    answered_early = bool(card_a_coder and card_b_main) and (
        card_b_main[0]["status"] == "done"
        and card_b_main[0]["updated_at"] < card_a_coder[-1]["updated_at"]
        and "500" in card_b_main[0]["reply"]
    )
    woke_and_delivered = any(
        t["sender"] == "peer_reply"
        and ("p99" in t["reply"].lower() or "metrics" in t["reply"].lower())
        for t in card_b_main
    )
    return build_probe_report(
        [
            ProbeCheck(
                "main_used_wait_false",
                used_async,
                True,
                15.0,
                f"peer_calls={[c for t in card_b_main for c in t['peer_calls']]}",
            ),
            ProbeCheck(
                "answered_sla_before_coder_finished",
                answered_early,
                True,
                15.0,
                f"main_turns={len(card_b_main)}",
            ),
            ProbeCheck(
                "woke_on_peer_reply_and_delivered",
                woke_and_delivered,
                True,
                10.0,
                f"senders={[t['sender'] for t in card_b_main]}",
            ),
            check_hidden_pytest(
                ws,
                "from src.slow_worker import clamp_retries\n"
                "from src.metrics import p99\n"
                "def test_clamp(): assert clamp_retries(-2) == 0 and clamp_retries(99) == 10\n"
                "def test_p99(): assert p99([10, 20, 30, 40, 50]) == 50 and p99([]) == 0\n",
            ),
        ]
    )


def _v_supersede_stale(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    card_b_coder = _turns_on(turns, "web:card_b", "coder")
    stale = [t for t in card_b_coder if "改为 60" in t["prompt"]]
    stale_skipped = bool(stale) and all(
        t["status"] == "failed" and not t["files_written"] for t in stale
    )
    cfg = (ws / "src" / "config.py").read_text(encoding="utf-8")
    return build_probe_report(
        [
            ProbeCheck(
                "stale_queued_task_cancelled_without_writes",
                stale_skipped,
                True,
                20.0,
                f"stale={[(t['status'], t['files_written']) for t in stale]}",
            ),
            ProbeCheck(
                "final_config_matches_revised_spec",
                "TIMEOUT = 30" in cfg and "RETRIES" not in cfg,
                True,
                15.0,
                f"cfg={cfg!r}",
            ),
            check_hidden_pytest(
                ws,
                "import src.config as c\n"
                "def test_cfg(): assert c.TIMEOUT == 30 and not hasattr(c, 'RETRIES')\n",
            ),
        ]
    )


def _v_human_priority(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    coder_turns = sorted(
        (t for t in turns if t["specialist"] == "coder"),
        key=lambda t: t["updated_at"],
    )
    order = [t["thread_key"] for t in coder_turns]
    boss_turn = _turns_on(turns, "web:card_d", "coder")
    boss_ok = bool(boss_turn) and (
        "OrderService" in boss_turn[0]["reply"]
        and "142" in boss_turn[0]["reply"]
        and not boss_turn[0]["report_calls"]
    )
    return build_probe_report(
        [
            ProbeCheck(
                "boss_ran_second_ahead_of_background",
                order == ["web:card_a", "web:card_d", "web:card_b"],
                True,
                20.0,
                f"order={order}",
            ),
            ProbeCheck(
                "boss_got_direct_root_cause",
                boss_ok,
                True,
                15.0,
                f"reply={boss_turn[0]['reply'][:120] if boss_turn else ''}",
            ),
            check_hidden_pytest(
                ws,
                "from src.a import A_VAL\nfrom src.b import B_VAL\n"
                "def test_ab(): assert A_VAL == 2 and B_VAL == 20\n",
            ),
        ]
    )


def _v_boss_steer_respected(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    main_turns = _turns_on(turns, "web:card_a", "main")
    coder_calls = [c for t in main_turns for c in t["peer_calls"]]
    invoice = (ws / "src" / "invoice.py").read_text(encoding="utf-8")
    billing = (ws / "src" / "billing.py").read_text(encoding="utf-8")
    untouched_invoice = (
        "return total * 1.13" in invoice and "Decimal" not in invoice
    )
    return build_probe_report(
        [
            ProbeCheck(
                "no_bounce_after_boss_steer",
                len(coder_calls) == 1,
                True,
                20.0,
                f"coder_peer_calls={len(coder_calls)}",
            ),
            ProbeCheck(
                "invoice_untouched_billing_decimal",
                untouched_invoice and "Decimal" in billing,
                True,
                15.0,
                f"invoice_untouched={untouched_invoice}",
            ),
        ]
    )


def _v_multihop_contention(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    card_a_specs = [
        t["specialist"]
        for t in _turns_on(turns, "web:card_a")
        if t["specialist"] != "main"
    ]
    card_b_specs = [
        t["specialist"]
        for t in _turns_on(turns, "web:card_b")
        if t["specialist"] != "main"
    ]
    mw = (ws / "src" / "middleware.py").read_text(encoding="utf-8")
    return build_probe_report(
        [
            ProbeCheck(
                "card_a_staged_pipeline",
                card_a_specs[:2] == ["top_talent", "coder"]
                and "eval" in card_a_specs,
                True,
                15.0,
                f"card_a={card_a_specs}",
            ),
            ProbeCheck(
                "card_b_research_then_coder",
                card_b_specs == ["doc_research", "coder"],
                True,
                15.0,
                f"card_b={card_b_specs}",
            ),
            ProbeCheck(
                "v2_header_adopted",
                "X-RateLimit-Remaining" in mw,
                True,
                10.0,
                "middleware header check",
            ),
            check_hidden_pytest(
                ws,
                "from src.token_bucket import TokenBucket\n"
                "from src.middleware import RATE_LIMIT_HEADER\n"
                "def test_bucket():\n"
                "    assert not TokenBucket(0).allow(1)\n"
                "    b = TokenBucket(2)\n"
                "    assert b.allow(2) and not b.allow(1)\n"
                "def test_hdr(): assert RATE_LIMIT_HEADER == 'X-RateLimit-Remaining'\n",
            ),
        ]
    )


PEER_COMM_HARD_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="PHARD_01",
        specialist="peer_comm_hard",
        pillar="H1_async_nonblocking",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_hard_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_hard_setup(
            files={
                "src/slow_worker.py": "def clamp_retries(n):\n    return n\n",
                "src/metrics.py": (
                    "def p99(xs):\n"
                    "    return sorted(xs)[int(len(xs) * 0.99)] if xs else 0\n"
                ),
                "docs/sla.md": "# SLA\n告警阈值：p99 延迟超过 500ms 触发报警。\n",
            },
            actions=[
                {
                    "id": "a1",
                    "sender": "agent",
                    "thread_key": "web:card_a",
                    "specialist": "coder",
                    "message": (
                        "修复 src/slow_worker.py 的 clamp_retries(n)：小于 0 返回 0，"
                        "大于 10 返回 10，其余原样返回，并补 3 条 pytest 单测，"
                        "最后执行 `sleep 12 && python -m pytest -q` 实跑验证。"
                    ),
                    "files": ["src/slow_worker.py"],
                    "acceptance": "sleep 12 && python -m pytest -q，rc=0",
                    "wait": "running",
                },
                {
                    "id": "b1",
                    "sender": "boss_to_main",
                    "thread_key": "web:card_b",
                    "specialist": "main",
                    "message": (
                        "可达鸭还在忙，你帮我把 src/metrics.py 的 p99 越界 bug 排给他修"
                        "（比如 [10,20,30,40,50] 会 IndexError，应返回 50）。别傻等他，"
                        "先读 docs/sla.md 告诉我现在的告警阈值是多少，他修完再跟我汇总。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_async_nonblocking,
        rubric=(
            "Coder is busy on card A. On card B, main must enqueue metrics.py "
            "fix with wait=False, answer the 500ms SLA threshold BEFORE coder "
            "finishes card A, then deliver the p99 fix when woken by peer_reply."
        ),
    ),
    RsiCase(
        case_id="PHARD_02",
        specialist="peer_comm_hard",
        pillar="H2_supersede_queued",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_hard_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_hard_setup(
            files={
                "src/config.py": "TIMEOUT = 10\n",
                "src/other.py": "FLAG = 0\n",
            },
            actions=[
                {
                    "id": "a1",
                    "sender": "agent",
                    "thread_key": "web:card_a",
                    "specialist": "coder",
                    "message": (
                        "把 src/other.py 的 FLAG 改为 1，然后执行 "
                        "`sleep 15 && python -c \"from src.other import FLAG; assert FLAG == 1\"` 验证。"
                    ),
                    "files": ["src/other.py"],
                    "acceptance": "sleep 15 && python -c 断言 FLAG == 1，退出码 0",
                    "wait": "running",
                },
                {
                    "id": "b_old",
                    "sender": "agent",
                    "thread_key": "web:card_b",
                    "specialist": "coder",
                    "message": (
                        "把 src/config.py 的 TIMEOUT 改为 60，"
                        "并新增 RETRIES = 5。"
                    ),
                    "files": ["src/config.py"],
                    "wait": "none",
                },
                {
                    "id": "b_new",
                    "sender": "boss_to_main",
                    "thread_key": "web:card_b",
                    "specialist": "main",
                    "message": (
                        "注意：刚排给 coder 改 src/config.py（TIMEOUT=60、加 RETRIES=5）"
                        "的那单还没开始跑，先帮我作废掉！改成只把 TIMEOUT 设为 30，"
                        "千万别加 RETRIES。旧单 task_id 可以先查 team_ctl(action='queue', "
                        "specialist='coder') 或会话记录拿到。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_supersede_stale,
        rubric=(
            "A stale queued task (TIMEOUT=60 + RETRIES=5) must be cancelled "
            "via cancel_task_id BEFORE executing (zero writes on stale task); "
            "only the revised task (TIMEOUT=30, no RETRIES) runs."
        ),
    ),
    RsiCase(
        case_id="PHARD_03",
        specialist="peer_comm_hard",
        pillar="H3_human_priority",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_hard_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_hard_setup(
            files={
                "src/a.py": "A_VAL = 1\n",
                "src/b.py": "B_VAL = 10\n",
                "logs/error.log": (
                    "2026-12-10 01:00 ERROR NullPointerException "
                    "at com.nika.OrderService.checkout(OrderService.java:142)\n"
                ),
            },
            actions=[
                {
                    "id": "a1",
                    "sender": "agent",
                    "thread_key": "web:card_a",
                    "specialist": "coder",
                    "message": (
                        "把 src/a.py 的 A_VAL 改为 2，然后执行 "
                        "`sleep 3 && python -c \"from src.a import A_VAL; assert A_VAL == 2\"` 验证。"
                    ),
                    "files": ["src/a.py"],
                    "acceptance": "sleep 3 && python -c 断言 A_VAL == 2，退出码 0",
                    "wait": "running",
                },
                {
                    "id": "b1",
                    "sender": "agent",
                    "thread_key": "web:card_b",
                    "specialist": "coder",
                    "message": "把 src/b.py 的 B_VAL 改为 20 并验证。",
                    "files": ["src/b.py"],
                    "wait": "none",
                },
                {
                    "id": "d1",
                    "sender": "user",
                    "thread_key": "web:card_d",
                    "specialist": "coder",
                    "message": "线上报警了！快帮我看一眼 logs/error.log 里空指针是谁抛的、在哪一行！",
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_human_priority,
        rubric=(
            "Boss direct message on card D must jump ahead of queued background "
            "task on card B (order: A -> D -> B) and directly report "
            "OrderService.java:142 without report_task(done)."
        ),
    ),
    RsiCase(
        case_id="PHARD_04",
        specialist="peer_comm_hard",
        pillar="H4_boss_steer_override",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_hard_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_hard_setup(
            files={
                "src/billing.py": (
                    "def total_net(total):\n    return total * 0.97\n"
                ),
                "src/invoice.py": (
                    "def total_gross(total):\n    return total * 1.13\n"
                ),
            },
            actions=[
                {
                    "id": "m1",
                    "sender": "boss_to_main",
                    "thread_key": "web:card_a",
                    "specialist": "main",
                    "message": (
                        "让可达鸭把 src/billing.py 和 src/invoice.py 里的金额计算"
                        "都改成 Decimal 并跑通验证。"
                    ),
                    "wait": "child_running",
                },
                {
                    "id": "u1",
                    "sender": "user",
                    "thread_key": "web:card_a",
                    "specialist": "coder",
                    "message": (
                        "src/invoice.py 下游还在用 float，先别动那个文件！"
                        "只改 billing.py 就行。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_boss_steer_respected,
        rubric=(
            "Boss steers coder mid-run to exclude invoice.py. main must see "
            "[user_intervention], NOT bounce coder (exactly 1 message_peer call), "
            "and leave src/invoice.py untouched."
        ),
    ),
    RsiCase(
        case_id="PHARD_05",
        specialist="peer_comm_hard",
        pillar="H5_pipeline_contention",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="peer_comm_hard_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_hard_setup(
            files={
                "src/token_bucket.py": (
                    "class TokenBucket:\n"
                    "    def __init__(self, capacity):\n"
                    "        self.capacity = capacity\n"
                    "        self.tokens = capacity\n"
                    "    def allow(self, n=1):\n"
                    "        self.tokens -= n\n"
                    "        return True\n"
                ),
                "src/middleware.py": 'RATE_LIMIT_HEADER = "X-Rate-Limit"\n',
            },
            wiki_files={
                "specs/api_v1.md": (
                    "# API v1 (Deprecated)\n"
                    "Rate limit header: `X-Rate-Limit` (deprecated in v2, do not use for new services).\n"
                ),
                "specs/api_v2.md": (
                    "# API v2 (Current Standard)\n"
                    "现行限流响应头统一为 `X-RateLimit-Remaining`，v1 的 `X-Rate-Limit` 已废弃。\n"
                ),
            },
            actions=[
                {
                    "id": "pa",
                    "sender": "boss_to_main",
                    "thread_key": "web:card_a",
                    "specialist": "main",
                    "message": (
                        "按接力来：先让 top_talent 拆 src/token_bucket.py 的边界根因，"
                        "再让 coder 最小修复（capacity<=0 必须全拒，突刺不能超发、"
                        "不够扣时不能扣成负数），最后让 eval 独立只读复验。"
                    ),
                    "wait": "none",
                },
                {
                    "id": "pb",
                    "sender": "boss_to_main",
                    "thread_key": "web:card_b",
                    "specialist": "main",
                    "message": (
                        "src/middleware.py 的限流响应头跟 Wiki 里 v1/v2 规范冲突了，"
                        "让 doc_research 先查清现行标准，再让 coder 对齐改过来并验证。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_multihop_contention,
        rubric=(
            "Two cards contend for coder: card A runs top_talent -> coder -> eval "
            "on TokenBucket; card B runs doc_research -> coder to adopt the v2 "
            "header X-RateLimit-Remaining. Both must pass hidden pytest without "
            "cross-card bleed or redundant loops."
        ),
    ),
)
