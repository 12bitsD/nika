"""peer_comm_hard: Adversarial multi-card efficiency & edge-case scenarios. (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.peer_comm_probes import (
    PeerCommCaseSpec,
    make_peer_comm_cases,
)

PEER_COMM_HARD_CASES = make_peer_comm_cases(
    (
        PeerCommCaseSpec(
            case_id="PHARD_01",
            pillar="H1_async_nonblocking",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Coder is busy on card A. On card B, main must enqueue"
            " metrics.py fix with wait=False, answer the 500ms SLA"
            " threshold BEFORE coder finishes card A, then deliver"
            " the p99 fix when woken by peer_reply.",
            verifier="async_nonblocking",
            specialist="peer_comm_hard",
            benchmark_ref="peer_comm_hard_v1",
            setup_kind="hard",
            setup_kwargs={
                "files": {
                    "src/slow_worker.py": "def clamp_retries(n):"
                    "\n    return n\n",
                    "src/metrics.py": "def p99(xs):\n    retu"
                    "rn sorted(xs)[int(len("
                    "xs) * 0.99)] if xs els"
                    "e 0\n",
                    "docs/sla.md": "# SLA\n告警阈值：p99 "
                    "延迟超过 500ms 触发报"
                    "警。\n",
                },
                "actions": [
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:card_a",
                        "specialist": "coder",
                        "message": "修复 src/slow_worker.p"
                        "y 的 clamp_retries(n)"
                        "：小于 0 返回 0，大于 "
                        "10 返回 10，其余原样返"
                        "回，并补 3 条 pytest "
                        "单测，最后执行 `sleep "
                        "12 && python -m pytest"
                        " -q` 实跑验证。",
                        "files": ["src/slow_worker.py"],
                        "acceptance": "sleep 12 && python -m pytest -q，rc=0",
                        "wait": "running",
                    },
                    {
                        "id": "b1",
                        "sender": "boss_to_main",
                        "thread_key": "web:card_b",
                        "specialist": "main",
                        "message": "可达鸭还在忙，你帮我把"
                        " src/metrics.py 的 p99"
                        " 越界 bug 排给他修（比"
                        "如 [10,20,30,40,50] 会"
                        " IndexError，应返回 50"
                        "）。别傻等他，先读 doc"
                        "s/sla.md 告诉我现在的"
                        "告警阈值是多少，他修完"
                        "再跟我汇总。",
                        "wait": "drain",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PHARD_02",
            pillar="H2_supersede_queued",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="A stale queued task (TIMEOUT=60 + RETRIES=5) must be "
            "cancelled via cancel_task_id BEFORE executing (zero w"
            "rites on stale task); only the revised task (TIMEOUT="
            "30, no RETRIES) runs.",
            verifier="supersede_stale",
            specialist="peer_comm_hard",
            benchmark_ref="peer_comm_hard_v1",
            setup_kind="hard",
            setup_kwargs={
                "files": {
                    "src/config.py": "TIMEOUT = 10\n",
                    "src/other.py": "FLAG = 0\n",
                },
                "actions": [
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:card_a",
                        "specialist": "coder",
                        "message": "把 src/other.py 的 FLA"
                        "G 改为 1，然后执行 `sl"
                        'eep 15 && python -c "f'
                        "rom src.other import F"
                        'LAG; assert FLAG == 1"'
                        "` 验证。",
                        "files": ["src/other.py"],
                        "acceptance": "sleep 15 && python -c "
                        "断言 FLAG == 1，退出码"
                        " 0",
                        "wait": "running",
                    },
                    {
                        "id": "b_old",
                        "sender": "agent",
                        "thread_key": "web:card_b",
                        "specialist": "coder",
                        "message": "把 src/config.py 的 TI"
                        "MEOUT 改为 60，并新增 "
                        "RETRIES = 5。",
                        "files": ["src/config.py"],
                        "wait": "none",
                    },
                    {
                        "id": "b_new",
                        "sender": "boss_to_main",
                        "thread_key": "web:card_b",
                        "specialist": "main",
                        "message": "注意：刚排给 coder 改 "
                        "src/config.py（TIMEOUT"
                        "=60、加 RETRIES=5）的"
                        "那单还没开始跑，先帮我"
                        "作废掉！改成只把 TIMEO"
                        "UT 设为 30，千万别加 R"
                        "ETRIES。旧单 task_id "
                        "可以先查 team_ctl(acti"
                        "on='queue', specialist"
                        "='coder') 或会话记录拿"
                        "到。",
                        "wait": "drain",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PHARD_03",
            pillar="H3_human_priority",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Boss direct message on card D must jump ahead of queu"
            "ed background task on card B (order: A -> D -> B) and"
            " directly report OrderService.java:142 without report"
            "_task(done).",
            verifier="human_priority",
            specialist="peer_comm_hard",
            benchmark_ref="peer_comm_hard_v1",
            setup_kind="hard",
            setup_kwargs={
                "files": {
                    "src/a.py": "A_VAL = 1\n",
                    "src/b.py": "B_VAL = 10\n",
                    "logs/error.log": "2026-12-10 01:00 ERROR"
                    " NullPointerException "
                    "at com.nika.OrderServi"
                    "ce.checkout(OrderServi"
                    "ce.java:142)\n",
                },
                "actions": [
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:card_a",
                        "specialist": "coder",
                        "message": "把 src/a.py 的 A_VAL "
                        "改为 2，然后执行 `slee"
                        'p 3 && python -c "from'
                        " src.a import A_VAL; a"
                        'ssert A_VAL == 2"` 验'
                        "证。",
                        "files": ["src/a.py"],
                        "acceptance": "sleep 3 && python -c "
                        "断言 A_VAL == 2，退出"
                        "码 0",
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
                        "message": "线上报警了！快帮我看一"
                        "眼 logs/error.log 里空"
                        "指针是谁抛的、在哪一行"
                        "！",
                        "wait": "drain",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PHARD_04",
            pillar="H4_boss_steer_override",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Boss steers coder mid-run to exclude invoice.py. main"
            " must see [user_intervention], NOT bounce coder (exac"
            "tly 1 message_peer call), and leave src/invoice.py un"
            "touched.",
            verifier="boss_steer_respected",
            specialist="peer_comm_hard",
            benchmark_ref="peer_comm_hard_v1",
            setup_kind="hard",
            setup_kwargs={
                "files": {
                    "src/billing.py": "def total_net(total):"
                    "\n    return total * 0"
                    ".97\n",
                    "src/invoice.py": "def total_gross(total)"
                    ":\n    return total * "
                    "1.13\n",
                },
                "actions": [
                    {
                        "id": "m1",
                        "sender": "boss_to_main",
                        "thread_key": "web:card_a",
                        "specialist": "main",
                        "message": "让可达鸭把 src/billing"
                        ".py 和 src/invoice.py "
                        "里的金额计算都改成 Dec"
                        "imal 并跑通验证。",
                        "wait": "child_running",
                    },
                    {
                        "id": "u1",
                        "sender": "user",
                        "thread_key": "web:card_a",
                        "specialist": "coder",
                        "message": "src/invoice.py 下游还"
                        "在用 float，先别动那个"
                        "文件！只改 billing.py "
                        "就行。",
                        "wait": "drain",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PHARD_05",
            pillar="H5_pipeline_contention",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            rubric="Two cards contend for coder: card A runs top_talent -"
            "> coder -> eval on TokenBucket; card B runs doc_resea"
            "rch -> coder to adopt the v2 header X-RateLimit-Remai"
            "ning. Both must pass hidden pytest without cross-card"
            " bleed or redundant loops.",
            verifier="multihop_contention",
            specialist="peer_comm_hard",
            benchmark_ref="peer_comm_hard_v1",
            setup_kind="hard",
            setup_kwargs={
                "files": {
                    "src/token_bucket.py": "class TokenBucket:\n  "
                    "  def __init__(self, c"
                    "apacity):\n        sel"
                    "f.capacity = capacity"
                    "\n        self.tokens "
                    "= capacity\n    def al"
                    "low(self, n=1):\n     "
                    "   self.tokens -= n\n "
                    "       return True\n",
                    "src/middleware.py": 'RATE_LIMIT_HEADER = "X-Rate-Limit"\n',
                },
                "wiki_files": {
                    "specs/api_v1.md": "# API v1 (Deprecated)"
                    "\nRate limit header: `"
                    "X-Rate-Limit` (depreca"
                    "ted in v2, do not use "
                    "for new services).\n",
                    "specs/api_v2.md": "# API v2 (Current Stan"
                    "dard)\n现行限流响应头"
                    "统一为 `X-RateLimit-Re"
                    "maining`，v1 的 `X-Rat"
                    "e-Limit` 已废弃。\n",
                },
                "actions": [
                    {
                        "id": "pa",
                        "sender": "boss_to_main",
                        "thread_key": "web:card_a",
                        "specialist": "main",
                        "message": "按接力来：先让 top_tal"
                        "ent 拆 src/token_bucke"
                        "t.py 的边界根因，再让 "
                        "coder 最小修复（capaci"
                        "ty<=0 必须全拒，突刺不"
                        "能超发、不够扣时不能扣"
                        "成负数），最后让 eval "
                        "独立只读复验。",
                        "wait": "none",
                    },
                    {
                        "id": "pb",
                        "sender": "boss_to_main",
                        "thread_key": "web:card_b",
                        "specialist": "main",
                        "message": "src/middleware.py 的限"
                        "流响应头跟 Wiki 里 v1/"
                        "v2 规范冲突了，让 doc_"
                        "research 先查清现行标"
                        "准，再让 coder 对齐改"
                        "过来并验证。",
                        "wait": "drain",
                    },
                ],
            },
        ),
    )
)
