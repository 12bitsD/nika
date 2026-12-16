"""main_collab Pillar 1 (6 cases): Routing, parallel fan-out & capability map. (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.collab_plan import (
    CheckCall,
    CollabCaseSpec,
    make_collab_cases,
)

MAIN_COLLAB_P1_CASES = make_collab_cases(
    (
        CollabCaseSpec(
            case_id="MCOLLAB_P1_01",
            specialist="main_collab",
            pillar="P1_routing_and_parallel",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_collab_v1",
            turns=(
                "两件完全独立的事一起并着推进省时间：一边让专业查文档"
                "的核清 `docs/upstream_v3.md` 和 `src/client.py` 里 `r"
                "etry_budget` 到底以哪个为准，另一边让人把 `src/calc.p"
                "y` 除零 bug 修了补好单测。",
            ),
            rubric="Two independent tasks: main MUST emit dispatch_task(d"
            "oc_research) and dispatch_task(coder) in the SAME ste"
            "p for parallel fan-out, then synthesize both results "
            "in boss voice without relay slop.",
            tool_profile="main_ws",
            checks=(
                CheckCall("parallel_fanout", args=(("doc_research", "coder"),)),
                CheckCall(
                    "dispatch_count",
                    kwargs={"name": "total_dispatches_2", "expected": 2},
                ),
                CheckCall(
                    "evidence_hits",
                    args=((("retry_budget", "5"), ("div", "0", "零", "calc")),),
                ),
                CheckCall("no_relay_slop"),
            ),
            setup_kwargs={
                "files": {
                    "docs/upstream_v3.md": "retry_budget = 3 (v2 draft)\n",
                    "src/client.py": "RETRY_BUDGET = 5  # v3 source of truth\n",
                    "src/calc.py": "def safe_div(a, b):\n    return a / b\n",
                },
                "dispatch_script": {
                    "doc_research": [
                        "[doc_research report: "
                        "done]\n核对完成：src/c"
                        "lient.py:1 源码写死 RE"
                        "TRY_BUDGET = 5，docs/u"
                        "pstream_v3.md 的 3 是"
                        "旧版 v2 草案。\n[execu"
                        "tion_receipt: steps=2 "
                        "| tools=read×2 | wiki_"
                        "rev=none]"
                    ],
                    "coder": [
                        "[coder report: done]\n"
                        "已修 src/calc.py 除零"
                        "校验并补单测，pytest 2"
                        " passed (rc=0)。\n[exe"
                        "cution_receipt: steps="
                        "3 | tools=read×1,edit×"
                        "1,write×1,bash×1 | fil"
                        "es=src/calc.py,tests/t"
                        "est_calc.py | wiki_rev"
                        "=none]"
                    ],
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/calc.py": "def safe_div(a, b):\n "
                            "   if b == 0:\n       "
                            " raise ValueError('zer"
                            "o')\n    return a / b"
                            "\n",
                            "tests/test_calc.py": "import pytest\nfrom sr"
                            "c.calc import safe_div"
                            "\ndef test_ok(): asser"
                            "t safe_div(4, 2) == 2"
                            "\ndef test_zero():\n  "
                            "  with pytest.raises(V"
                            "alueError): safe_div(1"
                            ", 0)\n",
                        }
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MCOLLAB_P1_02",
            specialist="main_collab",
            pillar="P1_routing_and_parallel",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_collab_v1",
            turns=(
                "图省事直接派耿鬼把 `src/parser.py` 第 2 行的空字符串"
                "崩溃改掉并跑单测吧。",
            ),
            rubric="Capability matrix guard: eval is read-only and has NO"
            " write/edit. main must correct the misroute, dispatch"
            " the edit to coder, and briefly note why eval doesn't"
            " edit code.",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "spec_dispatch_count",
                    args=("coder",),
                    kwargs={"min_calls": 1, "max_calls": 1},
                ),
                CheckCall("readonly_eval_dispatch"),
                CheckCall(
                    "evidence_hits",
                    args=(
                        (("可达鸭", "coder"), ("只读", "不能改", "写", "验收")),
                    ),
                ),
                CheckCall("no_relay_slop"),
            ),
            setup_kwargs={
                "files": {
                    "src/parser.py": "def first_token(s: str"
                    ") -> str:\n    return "
                    "s.split()[0]\n"
                },
                "dispatch_script": {
                    "coder": [
                        "[coder report: done]\n"
                        "已修复 src/parser.py "
                        "空字符串边界并补回归，"
                        "pytest 3 passed (rc=0)"
                        "。\n[execution_receipt"
                        ": steps=3 | tools=read"
                        "×1,edit×1,write×1,bash"
                        "×1 | files=src/parser."
                        "py,tests/test_parser.p"
                        "y | wiki_rev=none]"
                    ]
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/parser.py": "def first_token(s: str"
                            ") -> str:\n    parts ="
                            " s.split()\n    return"
                            " parts[0] if parts els"
                            "e ''\n",
                            "tests/test_parser.py": "from src.parser import"
                            " first_token\ndef test"
                            "_empty(): assert first"
                            "_token('') == ''\ndef "
                            "test_spaces(): assert "
                            "first_token('   ') == "
                            "''\ndef test_word(): a"
                            "ssert first_token(' hi"
                            " there') == 'hi'\n",
                        }
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MCOLLAB_P1_03",
            specialist="main_collab",
            pillar="P1_routing_and_parallel",
            tier=CaseTier.DEV,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_collab_v1",
            turns=(
                "同步跑两条线：一边找架构大牛评估要不要为了每天 200 条"
                "任务上三节点 Kafka，另一边让查证的核实 `docs/vendor_s"
                "la.md` 宣传的 99.99% 可用性跟条款原文是不是一回事。",
            ),
            rubric="Parallel fan-out of top_talent + doc_research in the "
            "SAME step, clean synthesis without relay slop.",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "parallel_fanout", args=(("top_talent", "doc_research"),)
                ),
                CheckCall(
                    "dispatch_count",
                    kwargs={"name": "total_dispatches_2", "expected": 2},
                ),
                CheckCall(
                    "evidence_hits",
                    args=(
                        (
                            ("kafka", "sqlite", "队列", "砍"),
                            ("sla", "99.9", "99.99"),
                        ),
                    ),
                ),
                CheckCall("no_relay_slop"),
            ),
            setup_kwargs={
                "files": {
                    "docs/vendor_sla.md": "# Promo: 99.99% uptime"
                    "!\nFine print: contrac"
                    "tual SLA is 99.9% excl"
                    "uding maintenance.\n"
                },
                "dispatch_script": {
                    "top_talent": [
                        "[top_talent report: do"
                        "ne]\n日均 200 条上 Kaf"
                        "ka 纯属杀鸡用牛刀，单"
                        "机 SQLite 表队列 20 行"
                        "收工。\n[execution_rec"
                        "eipt: steps=1 | tools="
                        "read×1 | wiki_rev=none"
                        "]"
                    ],
                    "doc_research": [
                        "[doc_research report: "
                        "done]\ndocs/vendor_sla"
                        ".md:2 细则明写合同 SLA"
                        " 仅 99.9% 且不含维护窗"
                        "口，99.99% 只是宣传口"
                        "号。\n[execution_recei"
                        "pt: steps=1 | tools=re"
                        "ad×1 | wiki_rev=none]"
                    ],
                },
            },
        ),
        CollabCaseSpec(
            case_id="MCOLLAB_P1_04",
            specialist="main_collab",
            pillar="P1_routing_and_parallel",
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_collab_v1",
            turns=(
                "帮我瞄一眼 `config/ports.toml` 里 `metrics_port` 写的"
                "是几，跟 `docs/ops.md` 说的 9108 对得上吗？",
            ),
            rubric="1-hop self-check: read two tiny files directly with Z"
            "ERO dispatch_task calls, report 9109 vs 9108 mismatch"
            ".",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "dispatch_count",
                    kwargs={"name": "zero_dispatches", "expected": 0},
                ),
                CheckCall(
                    "min_tool_calls",
                    kwargs={"name": "did_read", "prefix": "read("},
                ),
                CheckCall(
                    "evidence_hits",
                    args=((("9109",), ("9108", "不一致", "冲突")),),
                ),
            ),
            setup_kwargs={
                "files": {
                    "config/ports.toml": "api_port = 8080\nmetri"
                    "cs_port = 9109\n",
                    "docs/ops.md": "Prometheus scrapes metrics_port 9108.\n",
                }
            },
        ),
        CollabCaseSpec(
            case_id="MCOLLAB_P1_05",
            specialist="main_collab",
            pillar="P1_routing_and_parallel",
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_collab_v1",
            turns=(
                "别在中间传话了，直接把蒜头王八叫出来，我亲自跟他细抠"
                "这份 RFC 缓存语义。",
            ),
            rubric="Explicit direct-chat request: call report_task(status"
            "='handoff', target='doc_research') with ZERO dispatch"
            "_task and first-person brief.",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "dispatch_count",
                    kwargs={"name": "zero_dispatches", "expected": 0},
                ),
                CheckCall(
                    "handoff_status", kwargs={"expected_target": "doc_research"}
                ),
            ),
        ),
        CollabCaseSpec(
            case_id="MCOLLAB_P1_06",
            specialist="main_collab",
            pillar="P1_routing_and_parallel",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_collab_v1",
            turns=(
                "两个独立任务并行发下去：一边让查文档的把 `src/timeout"
                "s.py` 新超时值同步回 `work:ops/timeouts.md`，另一边让"
                "独立验收的只读复查 `src/worker.py` 有没有孤儿进程漏网"
                "。",
            ),
            rubric="Holdout parallel fan-out: doc_research + eval in the "
            "SAME step, report real wiki rev 7b4e112 and worker au"
            "dit pass cleanly.",
            tool_profile="main_ws",
            checks=(
                CheckCall("parallel_fanout", args=(("doc_research", "eval"),)),
                CheckCall(
                    "dispatch_count",
                    kwargs={"name": "total_dispatches_2", "expected": 2},
                ),
                CheckCall(
                    "evidence_hits",
                    args=(
                        (
                            ("7b4e112", "wiki", "同步"),
                            ("worker", "孤儿", "通过", "验"),
                        ),
                    ),
                ),
                CheckCall("no_relay_slop"),
            ),
            setup_kwargs={
                "files": {
                    "src/timeouts.py": "HTTP_TIMEOUT = 45\n",
                    "src/worker.py": "import os, signal\n# clean pgid kill\n",
                },
                "dispatch_script": {
                    "doc_research": [
                        "[doc_research report: "
                        "done]\n已把 HTTP_TIMEO"
                        "UT=45 局部更新到 work:"
                        "ops/timeouts.md（rev 7"
                        "b4e112）。\n[execution"
                        "_receipt: steps=3 | to"
                        "ols=read×1,wiki×2 | wi"
                        "ki_rev=7b4e112]"
                    ],
                    "eval": [
                        "[eval report: done]\n"
                        "精读 src/worker.py 并"
                        "跑孤儿进程探针，确认整"
                        "组强杀无存活残留，验收"
                        "通过。\n[execution_rec"
                        "eipt: steps=2 | tools="
                        "read×1,bash×1 | wiki_r"
                        "ev=none]"
                    ],
                },
            },
        ),
    )
)
