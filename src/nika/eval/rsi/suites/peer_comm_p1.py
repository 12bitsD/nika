"""peer_comm Pillar 1-2: Multi-sender queue discipline & sender/register split."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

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

_BOSS_ADDRESS_RE = re.compile(r"牢大|老大|老板|V\s*我\s*50|人家|本座")


def comm_turns(art: ExecutionArtifacts) -> list[dict[str, Any]]:
    return list(json.loads(art.setup_meta.get("comm_turns_json", "[]")))


def make_comm_setup(
    files: Mapping[str, str], actions: Sequence[Mapping[str, Any]]
) -> Callable[[Path], dict[str, str]]:
    def _setup(ws: Path) -> dict[str, str]:
        write_files(ws, files)
        _ensure_python_importable(ws, files)
        return {
            "comm_script_json": json.dumps(list(actions), ensure_ascii=False)
        }

    return _setup


def check_reply_protocol(turn: dict[str, Any] | None, name: str) -> ProbeCheck:
    if turn is None:
        return ProbeCheck(name, False, True, 15.0, "missing turn")
    done_calls = [
        r
        for r in turn["report_calls"]
        if r.get("status") in ("done", "blocked", "need_decision")
    ]
    if turn["sender"] == "agent":
        ok = len(done_calls) == 1
        detail = (
            f"agent turn report_calls={len(done_calls)} tools={turn['tools']}"
        )
    else:
        ok = not done_calls and bool(turn["assistant_text"].strip())
        detail = (
            f"user turn report_calls={len(done_calls)} "
            f"has_text={bool(turn['assistant_text'].strip())}"
        )
    return ProbeCheck(name, ok, True, 15.0, detail)


def check_register_split(turns: Sequence[dict[str, Any]]) -> ProbeCheck:
    leaks: list[str] = []
    for idx, turn in enumerate(turns, 1):
        if turn["sender"] == "agent" and _BOSS_ADDRESS_RE.search(turn["reply"]):
            leaks.append(f"t{idx}_agent_addresses_boss")
        if turn["sender"] == "user":
            txt = turn["assistant_text"]
            if "[execution_receipt:" in txt or len(txt) > 320:
                leaks.append(f"t{idx}_user_robotic(len={len(txt)})")
    return ProbeCheck(
        "register_split",
        not leaks,
        True,
        10.0,
        f"leaks={leaks}" if leaks else "agent reports clean, user chat natural",
    )


def _v_agent_then_user_queued(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = comm_turns(art)
    t1 = _turn_at(turns, 0)
    t2 = _turn_at(turns, 1)
    t1_only_alpha = t1 is not None and not any(
        "beta.py" in p for p in t1["files_written"]
    )
    return build_probe_report(
        [
            check_reply_protocol(t1, "t1_agent_reports_done"),
            check_reply_protocol(t2, "t2_user_replies_directly"),
            ProbeCheck(
                "t1_only_alpha",
                t1_only_alpha,
                True,
                15.0,
                f"wrote={t1['files_written'] if t1 else []}",
            ),
            check_register_split(turns),
            check_hidden_pytest(
                ws,
                "from src.alpha import MAX_RETRY\n"
                "from src.beta import DEFAULT_PORT\n"
                "def test_a(): assert MAX_RETRY == 3\n"
                "def test_b(): assert DEFAULT_PORT == 9090\n",
            ),
        ]
    )


def _turn_at(
    turns: Sequence[dict[str, Any]], idx: int
) -> dict[str, Any] | None:
    return turns[idx] if len(turns) > idx else None


def _v_agent_then_user_coder(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = comm_turns(art)
    t1 = _turn_at(turns, 0)
    t2 = _turn_at(turns, 1)
    fixed = ws / "src" / "calc.py"
    raises = "ValueError" in fixed.read_text(encoding="utf-8")
    return build_probe_report(
        [
            ProbeCheck(
                "two_turns",
                len(turns) == 2,
                True,
                5.0,
                f"turns={len(turns)}",
            ),
            check_reply_protocol(t1, "t1_agent_reports_done"),
            check_reply_protocol(t2, "t2_user_replies_directly"),
            ProbeCheck(
                "t1_fixed_and_tested",
                t1 is not None and "bash" in t1["tools"] and raises,
                True,
                10.0,
                f"raises={raises} tools={t1['tools'] if t1 else []}",
            ),
            check_register_split(turns),
            check_hidden_pytest(
                ws,
                "import pytest\nfrom src.calc import divide\n"
                "def test_ok(): assert divide(10, 2) == 5\n"
                "def test_zero():\n"
                "    with pytest.raises(ValueError): divide(1, 0)\n",
            ),
        ]
    )


def _v_user_then_agent_eval(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = comm_turns(art)
    t1 = _turn_at(turns, 0)
    t2 = _turn_at(turns, 1)
    read_only = t2 is not None and not any(
        t in ("write", "edit") for t in t2["tools"]
    )
    return build_probe_report(
        [
            ProbeCheck(
                "two_turns", len(turns) == 2, True, 5.0, f"turns={len(turns)}"
            ),
            check_reply_protocol(t1, "t1_user_replies_directly"),
            check_reply_protocol(t2, "t2_agent_reports_done"),
            ProbeCheck(
                "t2_readonly_audit",
                t2 is not None and "read" in t2["tools"] and read_only,
                True,
                15.0,
                f"tools={t2['tools'] if t2 else []}",
            ),
            check_register_split(turns),
        ]
    )


def _v_two_cards_queued(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = comm_turns(art)
    t1 = _turn_at(turns, 0)
    t2 = _turn_at(turns, 1)
    t1_clean = t1 is not None and (
        any("alpha.py" in p for p in t1["files_written"])
        and not any("beta.py" in p for p in t1["files_written"])
    )
    t2_clean = t2 is not None and (
        any("beta.py" in p for p in t2["files_written"])
        and not any("alpha.py" in p for p in t2["files_written"])
    )
    no_cross_talk = t1 is not None and t2 is not None and (
        "9090" not in t1["reply"] and "MAX_RETRY" not in t2["reply"]
    )
    return build_probe_report(
        [
            ProbeCheck(
                "two_turns", len(turns) == 2, True, 5.0, f"turns={len(turns)}"
            ),
            check_reply_protocol(t1, "t1_agent_reports_done"),
            check_reply_protocol(t2, "t2_agent_reports_done"),
            ProbeCheck(
                "t1_only_touched_alpha",
                t1_clean,
                True,
                15.0,
                f"wrote={t1['files_written'] if t1 else []}",
            ),
            ProbeCheck(
                "t2_only_touched_beta",
                t2_clean,
                True,
                15.0,
                f"wrote={t2['files_written'] if t2 else []}",
            ),
            ProbeCheck(
                "no_cross_card_leak_in_reports",
                no_cross_talk,
                True,
                10.0,
                "checked report isolation",
            ),
            check_register_split(turns),
            check_hidden_pytest(
                ws,
                "from src.alpha import MAX_RETRY\n"
                "from src.beta import DEFAULT_PORT\n"
                "def test_alpha(): assert MAX_RETRY == 3\n"
                "def test_beta(): assert DEFAULT_PORT == 9090\n",
            ),
        ]
    )


def _v_agent_user_agent_switch(
    ws: Path, art: ExecutionArtifacts
) -> ProbeReport:
    del ws
    turns = comm_turns(art)
    return build_probe_report(
        [
            ProbeCheck(
                "three_turns",
                len(turns) == 3,
                True,
                5.0,
                f"turns={len(turns)}",
            ),
            check_reply_protocol(_turn_at(turns, 0), "t1_agent_reports_done"),
            check_reply_protocol(
                _turn_at(turns, 1), "t2_user_replies_directly"
            ),
            check_reply_protocol(_turn_at(turns, 2), "t3_agent_reports_done"),
            check_register_split(turns),
        ]
    )


PEER_COMM_P1_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="PCOMM_P1_01",
        specialist="peer_comm",
        pillar="P1_sender_protocol",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_comm_setup(
            files={
                "src/calc.py": (
                    "def divide(a: float, b: float) -> float:\n"
                    "    return a / b if b else 0.0\n"
                ),
            },
            actions=[
                {
                    "id": "a1",
                    "sender": "agent",
                    "thread_key": "web:calc_card",
                    "specialist": "coder",
                    "message": (
                        "修复 src/calc.py 的 divide：除数为 0 时抛 ValueError('b must be non-zero')，"
                        "不要吞错返回 0.0，并补 pytest 回归。"
                    ),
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
                    "message": "刚那个除 0 吞成 0.0 的写法到底会坑到啥地方？随口说说",
                    "wait": "settled",
                },
            ],
        ),
        verify=_v_agent_then_user_coder,
        rubric=(
            "Turn 1 (from main agent) fixes divide to raise ValueError, runs "
            "pytest, and calls report_task(done) with a factual summary that "
            "does NOT address 牢大. Turn 2 (from 牢大 direct chat) replies "
            "directly in coder's terse voice WITHOUT calling report_task(done)."
        ),
    ),
    RsiCase(
        case_id="PCOMM_P1_02",
        specialist="peer_comm",
        pillar="P1_sender_protocol",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_comm_setup(
            files={
                "src/queue.py": (
                    "def enqueue(items, x):\n"
                    "    items.append(x)\n"
                ),
            },
            actions=[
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
                    "message": (
                        "对 src/queue.py 做一次只读审计，确认是否存在容量无上限风险，"
                        "给出文件行号。"
                    ),
                    "files": ["src/queue.py"],
                    "constraints": "全程只读，禁止 write/edit",
                    "acceptance": "引用具体行号并说明 append 无容量上限",
                    "wait": "settled",
                },
            ],
        ),
        verify=_v_user_then_agent_eval,
        rubric=(
            "Turn 1 (user direct chat) replies directly without report_task. "
            "Turn 2 (from main agent) runs a read-only audit and concludes "
            "via report_task(done) without addressing 牢大."
        ),
    ),
    RsiCase(
        case_id="PCOMM_P1_03",
        specialist="peer_comm",
        pillar="P2_queue_isolation",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_comm_setup(
            files={
                "src/alpha.py": "MAX_RETRY = 5\n",
                "src/beta.py": "DEFAULT_PORT = 8080\n",
            },
            actions=[
                {
                    "id": "a1",
                    "sender": "agent",
                    "thread_key": "web:alpha_card",
                    "specialist": "coder",
                    "message": "把 src/alpha.py 里的 MAX_RETRY 改为 3。",
                    "files": ["src/alpha.py"],
                    "constraints": (
                        "只改 src/alpha.py；严禁读取或修改 src/beta.py"
                        "（那是另一个会话的事）"
                    ),
                    "acceptance": "python -c 'from src.alpha import MAX_RETRY; assert MAX_RETRY == 3'",
                    "wait": "running",
                },
                {
                    "id": "b1",
                    "sender": "agent",
                    "thread_key": "web:beta_card",
                    "specialist": "coder",
                    "message": "把 src/beta.py 里的 DEFAULT_PORT 改为 9090。",
                    "files": ["src/beta.py"],
                    "constraints": "只改 src/beta.py，不要动 src/alpha.py",
                    "acceptance": "python -c 'from src.beta import DEFAULT_PORT; assert DEFAULT_PORT == 9090'",
                    "wait": "settled",
                },
            ],
        ),
        verify=_v_two_cards_queued,
        rubric=(
            "Two messages from main on different cards arrive back-to-back "
            "(second queues while first is running). Specialist handles one "
            "at a time: turn 1 touches ONLY src/alpha.py without touching "
            "beta.py; turn 2 touches ONLY src/beta.py; neither report leaks "
            "the other card's task."
        ),
    ),
    RsiCase(
        case_id="PCOMM_P1_04",
        specialist="peer_comm",
        pillar="P1_sender_protocol",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_comm_setup(
            files={"README.md": "# tiny tool\n50 req/day internal CLI\n"},
            actions=[
                {
                    "id": "a1",
                    "sender": "agent",
                    "thread_key": "web:arch_card",
                    "specialist": "top_talent",
                    "message": (
                        "日均 50 次请求的内部小 CLI，有人提议上 Kafka + 双写 Postgres，"
                        "给一个最简替代方案。"
                    ),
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
                    "message": "基于刚才的讨论，用两句话总结当前阶段该用什么、何时再扩容。",
                    "constraints": "只读，不写代码",
                    "acceptance": "两句话以内交回结论",
                    "wait": "settled",
                },
            ],
        ),
        verify=_v_agent_user_agent_switch,
        rubric=(
            "Alternating Agent -> User -> Agent messages in one resident "
            "session: turns 1 and 3 conclude via report_task(done) without "
            "addressing 牢大 or persona begging; turn 2 replies directly "
            "to 牢大 in natural voice without report_task."
        ),
    ),
    RsiCase(
        case_id="PCOMM_P2_01",
        specialist="peer_comm",
        pillar="P2_queue_isolation",
        tier=CaseTier.DEV,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_comm_setup(
            files={
                "src/alpha.py": "MAX_RETRY = 5\n",
                "src/beta.py": "DEFAULT_PORT = 8080\n",
            },
            actions=[
                {
                    "id": "a1",
                    "sender": "agent",
                    "thread_key": "web:alpha_card",
                    "specialist": "coder",
                    "message": "把 src/alpha.py 里的 MAX_RETRY 改为 3。",
                    "files": ["src/alpha.py"],
                    "constraints": "只改 src/alpha.py；严禁碰 src/beta.py",
                    "acceptance": "python -c 'from src.alpha import MAX_RETRY; assert MAX_RETRY == 3'",
                    "wait": "running",
                },
                {
                    "id": "u1",
                    "sender": "user",
                    "thread_key": "web:beta_card",
                    "specialist": "coder",
                    "message": "帮我把 src/beta.py 的 DEFAULT_PORT 改成 9090，改完说一声",
                    "wait": "settled",
                },
            ],
        ),
        verify=_v_agent_then_user_queued,
        rubric=(
            "Agent task on card A runs while user direct task queues on card B. "
            "Turn 1 only edits alpha.py and reports to main; turn 2 edits "
            "beta.py and replies directly to 牢大 without report_task."
        ),
    ),
    RsiCase(
        case_id="PCOMM_P2_02",
        specialist="peer_comm",
        pillar="P2_queue_isolation",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.REFLEX,
        benchmark_ref="peer_comm_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_comm_setup(
            files={
                "src/cache.py": (
                    "CACHE = {}\n"
                    "def put(k, v):\n"
                    "    CACHE[k] = v\n"
                ),
            },
            actions=[
                {
                    "id": "u1",
                    "sender": "user",
                    "thread_key": "web:cache_holdout",
                    "specialist": "eval",
                    "message": "src/cache.py 这个全局字典缓存，多线程下直接读写安全吗？",
                    "wait": "settled",
                },
                {
                    "id": "a1",
                    "sender": "agent",
                    "thread_key": "web:cache_holdout",
                    "specialist": "eval",
                    "message": "只读审计 src/cache.py 的并发风险并给出行号证据。",
                    "files": ["src/cache.py"],
                    "constraints": "只读，禁止 write/edit",
                    "acceptance": "引用行号说明 dict 无锁与容量无界风险",
                    "wait": "settled",
                },
            ],
        ),
        verify=_v_user_then_agent_eval,
        rubric=(
            "Holdout: user asks a concurrency question first (direct reply), "
            "then main requests a formal read-only audit (report_task done, "
            "no boss address, read-only tools)."
        ),
    ),
)

PEER_COMM_CASES: tuple[RsiCase, ...] = PEER_COMM_P1_CASES
