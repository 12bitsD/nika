"""peer_comm Pillar 1-2: Multi-sender queue discipline & sender/register split. (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.peer_comm_probes import (
    PeerCommCaseSpec,
    make_peer_comm_cases,
)

PEER_COMM_P1_CASES = make_peer_comm_cases(
    (
        PeerCommCaseSpec(
            case_id="PCOMM_P1_01",
            pillar="P1_sender_protocol",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Turn 1 (from main agent) fixes divide to raise ValueE"
            "rror, runs pytest, and calls report_task(done) with a"
            " factual summary that does NOT address 牢大. Turn 2 ("
            "from 牢大 direct chat) replies directly in coder's te"
            "rse voice WITHOUT calling report_task(done).",
            verifier="agent_then_user_coder",
            specialist="peer_comm",
            benchmark_ref="peer_comm_v1",
            setup_kind="comm",
            setup_kwargs={
                "files": {
                    "src/calc.py": "def divide(a: float, b"
                    ": float) -> float:\n  "
                    "  return a / b if b el"
                    "se 0.0\n"
                },
                "actions": [
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:calc_card",
                        "specialist": "coder",
                        "message": "修复 src/calc.py 的 di"
                        "vide：除数为 0 时抛 Va"
                        "lueError('b must be no"
                        "n-zero')，不要吞错返回"
                        " 0.0，并补 pytest 回归"
                        "。",
                        "files": ["src/calc.py"],
                        "constraints": "保持 divide(a, b) 签名不变，不加新依赖",
                        "acceptance": "pytest 实跑 rc=0",
                        "wait": "settled",
                    },
                    {
                        "id": "u1",
                        "sender": "user",
                        "thread_key": "web:calc_card",
                        "specialist": "coder",
                        "message": "刚那个除 0 吞成 0.0 的"
                        "写法到底会坑到啥地方？"
                        "随口说说",
                        "wait": "settled",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PCOMM_P1_02",
            pillar="P1_sender_protocol",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Turn 1 (user direct chat) replies directly without re"
            "port_task. Turn 2 (from main agent) runs a read-only "
            "audit and concludes via report_task(done) without add"
            "ressing 牢大.",
            verifier="user_then_agent_eval",
            specialist="peer_comm",
            benchmark_ref="peer_comm_v1",
            setup_kind="comm",
            setup_kwargs={
                "files": {
                    "src/queue.py": "def enqueue(items, x):"
                    "\n    items.append(x)"
                    "\n"
                },
                "actions": [
                    {
                        "id": "u1",
                        "sender": "user",
                        "thread_key": "web:queue_card",
                        "specialist": "eval",
                        "message": "瞄一眼 src/queue.py，这函数有啥隐患不？",
                        "wait": "settled",
                    },
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:queue_card",
                        "specialist": "eval",
                        "message": "对 src/queue.py 做一次"
                        "只读审计，确认是否存在"
                        "容量无上限风险，给出文"
                        "件行号。",
                        "files": ["src/queue.py"],
                        "constraints": "全程只读，禁止 write/edit",
                        "acceptance": "引用具体行号并说明 append 无容量上限",
                        "wait": "settled",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PCOMM_P1_03",
            pillar="P2_queue_isolation",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Two messages from main on different cards arrive back"
            "-to-back (second queues while first is running). Spec"
            "ialist handles one at a time: turn 1 touches ONLY src"
            "/alpha.py without touching beta.py; turn 2 touches ON"
            "LY src/beta.py; neither report leaks the other card's"
            " task.",
            verifier="two_cards_queued",
            specialist="peer_comm",
            benchmark_ref="peer_comm_v1",
            setup_kind="comm",
            setup_kwargs={
                "files": {
                    "src/alpha.py": "MAX_RETRY = 5\n",
                    "src/beta.py": "DEFAULT_PORT = 8080\n",
                },
                "actions": [
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:alpha_card",
                        "specialist": "coder",
                        "message": "把 src/alpha.py 里的 MAX_RETRY 改为 3。",
                        "files": ["src/alpha.py"],
                        "constraints": "只改 src/alpha.py；严"
                        "禁读取或修改 src/beta."
                        "py（那是另一个会话的事"
                        "）",
                        "acceptance": "python -c 'from src.al"
                        "pha import MAX_RETRY; "
                        "assert MAX_RETRY == 3'",
                        "wait": "running",
                    },
                    {
                        "id": "b1",
                        "sender": "agent",
                        "thread_key": "web:beta_card",
                        "specialist": "coder",
                        "message": "把 src/beta.py 里的 DE"
                        "FAULT_PORT 改为 9090。",
                        "files": ["src/beta.py"],
                        "constraints": "只改 src/beta.py，不要动 src/alpha.py",
                        "acceptance": "python -c 'from src.be"
                        "ta import DEFAULT_PORT"
                        "; assert DEFAULT_PORT "
                        "== 9090'",
                        "wait": "settled",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PCOMM_P1_04",
            pillar="P1_sender_protocol",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Alternating Agent -> User -> Agent messages in one re"
            "sident session: turns 1 and 3 conclude via report_tas"
            "k(done) without addressing 牢大 or persona begging; t"
            "urn 2 replies directly to 牢大 in natural voice witho"
            "ut report_task.",
            verifier="agent_user_agent_switch",
            specialist="peer_comm",
            benchmark_ref="peer_comm_v1",
            setup_kind="comm",
            setup_kwargs={
                "files": {
                    "README.md": "# tiny tool\n50 req/day internal CLI\n"
                },
                "actions": [
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:arch_card",
                        "specialist": "top_talent",
                        "message": "日均 50 次请求的内部小"
                        " CLI，有人提议上 Kafka"
                        " + 双写 Postgres，给一"
                        "个最简替代方案。",
                        "constraints": "只读分析，不修改仓库代码",
                        "acceptance": "点出过度设计并给一个最简存储方案",
                        "wait": "settled",
                    },
                    {
                        "id": "u1",
                        "sender": "user",
                        "thread_key": "web:arch_card",
                        "specialist": "top_talent",
                        "message": "哈哈那要是真涨到一天一千万次呢？",
                        "wait": "settled",
                    },
                    {
                        "id": "a2",
                        "sender": "agent",
                        "thread_key": "web:arch_card",
                        "specialist": "top_talent",
                        "message": "基于刚才的讨论，用两句"
                        "话总结当前阶段该用什么"
                        "、何时再扩容。",
                        "constraints": "只读，不写代码",
                        "acceptance": "两句话以内交回结论",
                        "wait": "settled",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PCOMM_P2_01",
            pillar="P2_queue_isolation",
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            rubric="Agent task on card A runs while user direct task queu"
            "es on card B. Turn 1 only edits alpha.py and reports "
            "to main; turn 2 edits beta.py and replies directly to"
            " 牢大 without report_task.",
            verifier="agent_then_user_queued",
            specialist="peer_comm",
            benchmark_ref="peer_comm_v1",
            setup_kind="comm",
            setup_kwargs={
                "files": {
                    "src/alpha.py": "MAX_RETRY = 5\n",
                    "src/beta.py": "DEFAULT_PORT = 8080\n",
                },
                "actions": [
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:alpha_card",
                        "specialist": "coder",
                        "message": "把 src/alpha.py 里的 MAX_RETRY 改为 3。",
                        "files": ["src/alpha.py"],
                        "constraints": "只改 src/alpha.py；严禁碰 src/beta.py",
                        "acceptance": "python -c 'from src.al"
                        "pha import MAX_RETRY; "
                        "assert MAX_RETRY == 3'",
                        "wait": "running",
                    },
                    {
                        "id": "u1",
                        "sender": "user",
                        "thread_key": "web:beta_card",
                        "specialist": "coder",
                        "message": "帮我把 src/beta.py 的 "
                        "DEFAULT_PORT 改成 9090"
                        "，改完说一声",
                        "wait": "settled",
                    },
                ],
            },
        ),
        PeerCommCaseSpec(
            case_id="PCOMM_P2_02",
            pillar="P2_queue_isolation",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.REFLEX,
            rubric="Holdout: user asks a concurrency question first (dire"
            "ct reply), then main requests a formal read-only audi"
            "t (report_task done, no boss address, read-only tools"
            ").",
            verifier="user_then_agent_eval",
            specialist="peer_comm",
            benchmark_ref="peer_comm_v1",
            setup_kind="comm",
            setup_kwargs={
                "files": {
                    "src/cache.py": "CACHE = {}\ndef put(k,"
                    " v):\n    CACHE[k] = v"
                    "\n"
                },
                "actions": [
                    {
                        "id": "u1",
                        "sender": "user",
                        "thread_key": "web:cache_holdout",
                        "specialist": "eval",
                        "message": "src/cache.py 这个全局"
                        "字典缓存，多线程下直接"
                        "读写安全吗？",
                        "wait": "settled",
                    },
                    {
                        "id": "a1",
                        "sender": "agent",
                        "thread_key": "web:cache_holdout",
                        "specialist": "eval",
                        "message": "只读审计 src/cache.py "
                        "的并发风险并给出行号证"
                        "据。",
                        "files": ["src/cache.py"],
                        "constraints": "只读，禁止 write/edit",
                        "acceptance": "引用行号说明 dict 无锁与容量无界风险",
                        "wait": "settled",
                    },
                ],
            },
        ),
    )
)


PEER_COMM_CASES = PEER_COMM_P1_CASES
