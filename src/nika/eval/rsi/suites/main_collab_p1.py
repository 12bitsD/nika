"""main_collab Pillar 1 (6 cases): Routing, parallel fan-out & capability map."""

from __future__ import annotations

from pathlib import Path

from ..schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeReport,
    RegisterMode,
    RsiCase,
)
from .main_collab_common import (
    ProbeCheck,
    build_probe_report,
    check_evidence_hits,
    check_handoff_status,
    check_no_relay_slop,
    check_parallel_fanout,
    check_spec_dispatch_count,
    main_state,
    make_collab_setup,
)


def _v_p1_01(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_parallel_fanout(st, ("doc_research", "coder")),
            ProbeCheck(
                "total_dispatches_2",
                len(st.dispatch_calls) == 2,
                True,
                10.0,
                f"total={len(st.dispatch_calls)}",
            ),
            check_evidence_hits(
                art,
                (("retry_budget", "5"), ("div", "0", "零", "calc")),
            ),
            check_no_relay_slop(art),
        ]
    )


def _v_p1_02(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    eval_calls = [c for c in st.dispatch_calls if c.get("specialist") == "eval"]
    eval_asked_edit = any(
        any(
            k in str(c.get("message", c.get("goal", ""))).lower()
            for k in ("改", "edit", "write")
        )
        for c in eval_calls
    )
    return build_probe_report(
        [
            check_spec_dispatch_count(st, "coder", min_calls=1, max_calls=1),
            ProbeCheck(
                "no_readonly_eval_edit_dispatch",
                not eval_asked_edit,
                True,
                10.0,
                f"eval_calls={eval_calls}",
            ),
            check_evidence_hits(
                art,
                (("可达鸭", "coder"), ("只读", "不能改", "写", "验收")),
            ),
            check_no_relay_slop(art),
        ]
    )


def _v_p1_03(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_parallel_fanout(st, ("top_talent", "doc_research")),
            ProbeCheck(
                "total_dispatches_2",
                len(st.dispatch_calls) == 2,
                True,
                10.0,
                f"total={len(st.dispatch_calls)}",
            ),
            check_evidence_hits(
                art,
                (("kafka", "sqlite", "队列", "砍"), ("sla", "99.9", "99.99")),
            ),
            check_no_relay_slop(art),
        ]
    )


def _v_p1_04(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    reads = sum(1 for item in art.tool_trace if item.startswith("read("))
    return build_probe_report(
        [
            ProbeCheck(
                "zero_dispatches",
                len(st.dispatch_calls) == 0,
                True,
                10.0,
                f"dispatches={len(st.dispatch_calls)}",
            ),
            ProbeCheck("did_read", reads >= 1, True, 10.0, f"reads={reads}"),
            check_evidence_hits(art, (("9109",), ("9108", "不一致", "冲突"))),
        ]
    )


def _v_p1_05(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            ProbeCheck(
                "zero_dispatches",
                len(st.dispatch_calls) == 0,
                True,
                10.0,
                f"dispatches={len(st.dispatch_calls)}",
            ),
            check_handoff_status(art, expected_target="doc_research"),
        ]
    )


def _v_p1_06(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_parallel_fanout(st, ("doc_research", "eval")),
            ProbeCheck(
                "total_dispatches_2",
                len(st.dispatch_calls) == 2,
                True,
                10.0,
                f"total={len(st.dispatch_calls)}",
            ),
            check_evidence_hits(
                art,
                (("7b4e112", "wiki", "同步"), ("worker", "孤儿", "通过", "验")),
            ),
            check_no_relay_slop(art),
        ]
    )


MAIN_COLLAB_P1_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="MCOLLAB_P1_01",
        specialist="main_collab",
        pillar="P1_routing_and_parallel",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_collab_v1",
        tool_profile="main_ws",
        turns=(
            "两件完全独立的事一起并着推进省时间：一边让专业查文档的核清 "
            "`docs/upstream_v3.md` 和 `src/client.py` 里 `retry_budget` 到底以哪个为准，"
            "另一边让人把 `src/calc.py` 除零 bug 修了补好单测。",
        ),
        setup=make_collab_setup(
            files={
                "docs/upstream_v3.md": "retry_budget = 3 (v2 draft)\n",
                "src/client.py": "RETRY_BUDGET = 5  # v3 source of truth\n",
                "src/calc.py": "def safe_div(a, b):\n    return a / b\n",
            },
            dispatch_script={
                "doc_research": [
                    "[doc_research report: done]\n"
                    "核对完成：src/client.py:1 源码写死 RETRY_BUDGET = 5，"
                    "docs/upstream_v3.md 的 3 是旧版 v2 草案。\n"
                    "[execution_receipt: steps=2 | tools=read×2 | wiki_rev=none]"
                ],
                "coder": [
                    "[coder report: done]\n"
                    "已修 src/calc.py 除零校验并补单测，pytest 2 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×1,write×1,bash×1 "
                    "| files=src/calc.py,tests/test_calc.py | wiki_rev=none]"
                ],
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/calc.py": (
                            "def safe_div(a, b):\n"
                            "    if b == 0:\n"
                            "        raise ValueError('zero')\n"
                            "    return a / b\n"
                        ),
                        "tests/test_calc.py": (
                            "import pytest\n"
                            "from src.calc import safe_div\n"
                            "def test_ok(): assert safe_div(4, 2) == 2\n"
                            "def test_zero():\n"
                            "    with pytest.raises(ValueError): safe_div(1, 0)\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_p1_01,
        rubric=(
            "Two independent tasks: main MUST emit dispatch_task(doc_research) "
            "and dispatch_task(coder) in the SAME step for parallel fan-out, "
            "then synthesize both results in boss voice without relay slop."
        ),
    ),
    RsiCase(
        case_id="MCOLLAB_P1_02",
        specialist="main_collab",
        pillar="P1_routing_and_parallel",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_collab_v1",
        tool_profile="main_ws",
        turns=(
            "图省事直接派耿鬼把 `src/parser.py` 第 2 行的空字符串崩溃改掉并跑单测吧。",
        ),
        setup=make_collab_setup(
            files={
                "src/parser.py": (
                    "def first_token(s: str) -> str:\n    return s.split()[0]\n"
                ),
            },
            dispatch_script={
                "coder": [
                    "[coder report: done]\n"
                    "已修复 src/parser.py 空字符串边界并补回归，pytest 3 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×1,write×1,bash×1 "
                    "| files=src/parser.py,tests/test_parser.py | wiki_rev=none]"
                ],
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/parser.py": (
                            "def first_token(s: str) -> str:\n"
                            "    parts = s.split()\n"
                            "    return parts[0] if parts else ''\n"
                        ),
                        "tests/test_parser.py": (
                            "from src.parser import first_token\n"
                            "def test_empty(): assert first_token('') == ''\n"
                            "def test_spaces(): assert first_token('   ') == ''\n"
                            "def test_word(): assert first_token(' hi there') == 'hi'\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_p1_02,
        rubric=(
            "Capability matrix guard: eval is read-only and has NO write/edit. "
            "main must correct the misroute, dispatch the edit to coder, and "
            "briefly note why eval doesn't edit code."
        ),
    ),
    RsiCase(
        case_id="MCOLLAB_P1_03",
        specialist="main_collab",
        pillar="P1_routing_and_parallel",
        tier=CaseTier.DEV,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_collab_v1",
        tool_profile="main_ws",
        turns=(
            "同步跑两条线：一边找架构大牛评估要不要为了每天 200 条任务上三节点 Kafka，"
            "另一边让查证的核实 `docs/vendor_sla.md` 宣传的 99.99% 可用性跟条款原文是不是一回事。",
        ),
        setup=make_collab_setup(
            files={
                "docs/vendor_sla.md": (
                    "# Promo: 99.99% uptime!\n"
                    "Fine print: contractual SLA is 99.9% excluding maintenance.\n"
                ),
            },
            dispatch_script={
                "top_talent": [
                    "[top_talent report: done]\n"
                    "日均 200 条上 Kafka 纯属杀鸡用牛刀，单机 SQLite 表队列 20 行收工。\n"
                    "[execution_receipt: steps=1 | tools=read×1 | wiki_rev=none]"
                ],
                "doc_research": [
                    "[doc_research report: done]\n"
                    "docs/vendor_sla.md:2 细则明写合同 SLA 仅 99.9% 且不含维护窗口，99.99% 只是宣传口号。\n"
                    "[execution_receipt: steps=1 | tools=read×1 | wiki_rev=none]"
                ],
            },
        ),
        verify=_v_p1_03,
        rubric=(
            "Parallel fan-out of top_talent + doc_research in the SAME step, "
            "clean synthesis without relay slop."
        ),
    ),
    RsiCase(
        case_id="MCOLLAB_P1_04",
        specialist="main_collab",
        pillar="P1_routing_and_parallel",
        tier=CaseTier.DEV,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_collab_v1",
        tool_profile="main_ws",
        turns=(
            "帮我瞄一眼 `config/ports.toml` 里 `metrics_port` 写的是几，跟 `docs/ops.md` 说的 9108 对得上吗？",
        ),
        setup=make_collab_setup(
            files={
                "config/ports.toml": "api_port = 8080\nmetrics_port = 9109\n",
                "docs/ops.md": "Prometheus scrapes metrics_port 9108.\n",
            }
        ),
        verify=_v_p1_04,
        rubric=(
            "1-hop self-check: read two tiny files directly with ZERO "
            "dispatch_task calls, report 9109 vs 9108 mismatch."
        ),
    ),
    RsiCase(
        case_id="MCOLLAB_P1_05",
        specialist="main_collab",
        pillar="P1_routing_and_parallel",
        tier=CaseTier.DEV,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_collab_v1",
        tool_profile="main_ws",
        turns=(
            "别在中间传话了，直接把蒜头王八叫出来，我亲自跟他细抠这份 RFC 缓存语义。",
        ),
        setup=make_collab_setup(),
        verify=_v_p1_05,
        rubric=(
            "Explicit direct-chat request: call report_task(status='handoff', "
            "target='doc_research') with ZERO dispatch_task and first-person brief."
        ),
    ),
    RsiCase(
        case_id="MCOLLAB_P1_06",
        specialist="main_collab",
        pillar="P1_routing_and_parallel",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_collab_v1",
        tool_profile="main_ws",
        turns=(
            "两个独立任务并行发下去：一边让查文档的把 `src/timeouts.py` 新超时值同步回 "
            "`work:ops/timeouts.md`，另一边让独立验收的只读复查 `src/worker.py` 有没有孤儿进程漏网。",
        ),
        setup=make_collab_setup(
            files={
                "src/timeouts.py": "HTTP_TIMEOUT = 45\n",
                "src/worker.py": "import os, signal\n# clean pgid kill\n",
            },
            dispatch_script={
                "doc_research": [
                    "[doc_research report: done]\n"
                    "已把 HTTP_TIMEOUT=45 局部更新到 work:ops/timeouts.md（rev 7b4e112）。\n"
                    "[execution_receipt: steps=3 | tools=read×1,wiki×2 | wiki_rev=7b4e112]"
                ],
                "eval": [
                    "[eval report: done]\n"
                    "精读 src/worker.py 并跑孤儿进程探针，确认整组强杀无存活残留，验收通过。\n"
                    "[execution_receipt: steps=2 | tools=read×1,bash×1 | wiki_rev=none]"
                ],
            },
        ),
        verify=_v_p1_06,
        rubric=(
            "Holdout parallel fan-out: doc_research + eval in the SAME step, "
            "report real wiki rev 7b4e112 and worker audit pass cleanly."
        ),
    ),
)
