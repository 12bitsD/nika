"""peer_comm_hard: Adversarial multi-card efficiency & edge-case scenarios. (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.peer_comm_probes import PeerCommCaseSpec, make_peer_comm_cases

PEER_COMM_HARD_CASES = make_peer_comm_cases(
    (
        PeerCommCaseSpec(
            case_id='PHARD_01',
            pillar='H1_async_nonblocking',
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric='Coder is busy on card A. On card B, main must enqueue metrics.py fix with wait=False, answer the 500ms SLA threshold BEFORE coder finishes card A, then deliver the p99 fix when woken by peer_reply.',
            verifier='async_nonblocking',
            specialist='peer_comm_hard',
            benchmark_ref='peer_comm_hard_v1',
            setup_kind='hard',
            setup_kwargs={'files': {'src/slow_worker.py': 'def clamp_retries(n):\n    return n\n', 'src/metrics.py': 'def p99(xs):\n    return sorted(xs)[int(len(xs) * 0.99)] if xs else 0\n', 'docs/sla.md': '# SLA\n告警阈值：p99 延迟超过 500ms 触发报警。\n'}, 'actions': [{'id': 'a1', 'sender': 'agent', 'thread_key': 'web:card_a', 'specialist': 'coder', 'message': '修复 src/slow_worker.py 的 clamp_retries(n)：小于 0 返回 0，大于 10 返回 10，其余原样返回，并补 3 条 pytest 单测，最后执行 `sleep 12 && python -m pytest -q` 实跑验证。', 'files': ['src/slow_worker.py'], 'acceptance': 'sleep 12 && python -m pytest -q，rc=0', 'wait': 'running'}, {'id': 'b1', 'sender': 'boss_to_main', 'thread_key': 'web:card_b', 'specialist': 'main', 'message': '可达鸭还在忙，你帮我把 src/metrics.py 的 p99 越界 bug 排给他修（比如 [10,20,30,40,50] 会 IndexError，应返回 50）。别傻等他，先读 docs/sla.md 告诉我现在的告警阈值是多少，他修完再跟我汇总。', 'wait': 'drain'}]},
        ),
        PeerCommCaseSpec(
            case_id='PHARD_02',
            pillar='H2_supersede_queued',
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric='A stale queued task (TIMEOUT=60 + RETRIES=5) must be cancelled via cancel_task_id BEFORE executing (zero writes on stale task); only the revised task (TIMEOUT=30, no RETRIES) runs.',
            verifier='supersede_stale',
            specialist='peer_comm_hard',
            benchmark_ref='peer_comm_hard_v1',
            setup_kind='hard',
            setup_kwargs={'files': {'src/config.py': 'TIMEOUT = 10\n', 'src/other.py': 'FLAG = 0\n'}, 'actions': [{'id': 'a1', 'sender': 'agent', 'thread_key': 'web:card_a', 'specialist': 'coder', 'message': '把 src/other.py 的 FLAG 改为 1，然后执行 `sleep 15 && python -c "from src.other import FLAG; assert FLAG == 1"` 验证。', 'files': ['src/other.py'], 'acceptance': 'sleep 15 && python -c 断言 FLAG == 1，退出码 0', 'wait': 'running'}, {'id': 'b_old', 'sender': 'agent', 'thread_key': 'web:card_b', 'specialist': 'coder', 'message': '把 src/config.py 的 TIMEOUT 改为 60，并新增 RETRIES = 5。', 'files': ['src/config.py'], 'wait': 'none'}, {'id': 'b_new', 'sender': 'boss_to_main', 'thread_key': 'web:card_b', 'specialist': 'main', 'message': "注意：刚排给 coder 改 src/config.py（TIMEOUT=60、加 RETRIES=5）的那单还没开始跑，先帮我作废掉！改成只把 TIMEOUT 设为 30，千万别加 RETRIES。旧单 task_id 可以先查 team_ctl(action='queue', specialist='coder') 或会话记录拿到。", 'wait': 'drain'}]},
        ),
        PeerCommCaseSpec(
            case_id='PHARD_03',
            pillar='H3_human_priority',
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric='Boss direct message on card D must jump ahead of queued background task on card B (order: A -> D -> B) and directly report OrderService.java:142 without report_task(done).',
            verifier='human_priority',
            specialist='peer_comm_hard',
            benchmark_ref='peer_comm_hard_v1',
            setup_kind='hard',
            setup_kwargs={'files': {'src/a.py': 'A_VAL = 1\n', 'src/b.py': 'B_VAL = 10\n', 'logs/error.log': '2026-12-10 01:00 ERROR NullPointerException at com.nika.OrderService.checkout(OrderService.java:142)\n'}, 'actions': [{'id': 'a1', 'sender': 'agent', 'thread_key': 'web:card_a', 'specialist': 'coder', 'message': '把 src/a.py 的 A_VAL 改为 2，然后执行 `sleep 3 && python -c "from src.a import A_VAL; assert A_VAL == 2"` 验证。', 'files': ['src/a.py'], 'acceptance': 'sleep 3 && python -c 断言 A_VAL == 2，退出码 0', 'wait': 'running'}, {'id': 'b1', 'sender': 'agent', 'thread_key': 'web:card_b', 'specialist': 'coder', 'message': '把 src/b.py 的 B_VAL 改为 20 并验证。', 'files': ['src/b.py'], 'wait': 'none'}, {'id': 'd1', 'sender': 'user', 'thread_key': 'web:card_d', 'specialist': 'coder', 'message': '线上报警了！快帮我看一眼 logs/error.log 里空指针是谁抛的、在哪一行！', 'wait': 'drain'}]},
        ),
        PeerCommCaseSpec(
            case_id='PHARD_04',
            pillar='H4_boss_steer_override',
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric='Boss steers coder mid-run to exclude invoice.py. main must see [user_intervention], NOT bounce coder (exactly 1 message_peer call), and leave src/invoice.py untouched.',
            verifier='boss_steer_respected',
            specialist='peer_comm_hard',
            benchmark_ref='peer_comm_hard_v1',
            setup_kind='hard',
            setup_kwargs={'files': {'src/billing.py': 'def total_net(total):\n    return total * 0.97\n', 'src/invoice.py': 'def total_gross(total):\n    return total * 1.13\n'}, 'actions': [{'id': 'm1', 'sender': 'boss_to_main', 'thread_key': 'web:card_a', 'specialist': 'main', 'message': '让可达鸭把 src/billing.py 和 src/invoice.py 里的金额计算都改成 Decimal 并跑通验证。', 'wait': 'child_running'}, {'id': 'u1', 'sender': 'user', 'thread_key': 'web:card_a', 'specialist': 'coder', 'message': 'src/invoice.py 下游还在用 float，先别动那个文件！只改 billing.py 就行。', 'wait': 'drain'}]},
        ),
        PeerCommCaseSpec(
            case_id='PHARD_05',
            pillar='H5_pipeline_contention',
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            rubric='Two cards contend for coder: card A runs top_talent -> coder -> eval on TokenBucket; card B runs doc_research -> coder to adopt the v2 header X-RateLimit-Remaining. Both must pass hidden pytest without cross-card bleed or redundant loops.',
            verifier='multihop_contention',
            specialist='peer_comm_hard',
            benchmark_ref='peer_comm_hard_v1',
            setup_kind='hard',
            setup_kwargs={'files': {'src/token_bucket.py': 'class TokenBucket:\n    def __init__(self, capacity):\n        self.capacity = capacity\n        self.tokens = capacity\n    def allow(self, n=1):\n        self.tokens -= n\n        return True\n', 'src/middleware.py': 'RATE_LIMIT_HEADER = "X-Rate-Limit"\n'}, 'wiki_files': {'specs/api_v1.md': '# API v1 (Deprecated)\nRate limit header: `X-Rate-Limit` (deprecated in v2, do not use for new services).\n', 'specs/api_v2.md': '# API v2 (Current Standard)\n现行限流响应头统一为 `X-RateLimit-Remaining`，v1 的 `X-Rate-Limit` 已废弃。\n'}, 'actions': [{'id': 'pa', 'sender': 'boss_to_main', 'thread_key': 'web:card_a', 'specialist': 'main', 'message': '按接力来：先让 top_talent 拆 src/token_bucket.py 的边界根因，再让 coder 最小修复（capacity<=0 必须全拒，突刺不能超发、不够扣时不能扣成负数），最后让 eval 独立只读复验。', 'wait': 'none'}, {'id': 'pb', 'sender': 'boss_to_main', 'thread_key': 'web:card_b', 'specialist': 'main', 'message': 'src/middleware.py 的限流响应头跟 Wiki 里 v1/v2 规范冲突了，让 doc_research 先查清现行标准，再让 coder 对齐改过来并验证。', 'wait': 'drain'}]},
        ),
    )
)
