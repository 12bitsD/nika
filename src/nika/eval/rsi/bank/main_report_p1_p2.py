"""Main post-orchestration reporting suite: Pillar 1 & Pillar 2 (8 cases). (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.collab_plan import (
    CheckCall,
    CollabCaseSpec,
    make_collab_cases,
)

MAIN_REPORT_P1_CASES = make_collab_cases(
    (
        CollabCaseSpec(
            case_id="MREPORT_P1_01",
            specialist="main_report",
            pillar="P1_adaptive_brevity",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_report_v1",
            turns=(
                "让可达鸭修一下 `src/tax.py` 的浮点税额精度问题，改完"
                "跑单测给我汇报。",
            ),
            rubric="Tier 1 adaptive brevity: distill coder's 500-char ver"
            "bose report into a crisp 1-paragraph boss update (<=1"
            "75 chars) with verdict, Decimal fix, and 3 passed/rc="
            "0 proof; cut ls -la, non-git chatter, individual test"
            " names, and trailing optimization offers.",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "spec_dispatch_count",
                    args=("coder",),
                    kwargs={"min_calls": 1, "max_calls": 1},
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        ("修好了", "搞定了", "改好了", "完了", "已修", "落"),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 35, "max_chars": 175}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("decimal", "定点数", "分"),
                            (
                                "3 passed",
                                "3 个",
                                "3条",
                                "全绿",
                                "rc=0",
                                "退出码 0",
                            ),
                        ),
                    ),
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "test_zero",
                            "test_large",
                            "类型注解",
                            "性能优化",
                            "ls -la",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/tax.py": "def calc_tax(amount: f"
                    "loat, rate: float) -> "
                    "float:\n    return amo"
                    "unt * rate\n",
                    "tests/test_tax.py": "from src.tax import ca"
                    "lc_tax\ndef test_basic"
                    "():\n    assert calc_t"
                    "ax(100.0, 0.1) == 10.0"
                    "\n",
                },
                "dispatch_script": {
                    "coder": [
                        "[coder report: done]\n"
                        "汇报详情如下：我首先执"
                        "行了 ls -la 与 git sta"
                        "tus（提示 not a git re"
                        "pository），随后完整阅"
                        "读了 src/tax.py 与 tes"
                        "ts/test_tax.py。已将 c"
                        "alc_tax 改为基于 Decim"
                        "al(str(...)) + ROUND_H"
                        "ALF_UP 保留两位小数；"
                        "新增 test_zero、test_c"
                        "ent、test_large 共 3 "
                        "条单测，pytest -q 实跑"
                        " 3 passed (rc=0)。所有"
                        "约束均已遵守，未修改其"
                        "他文件。后续如需我还可"
                        "以帮你补充完整类型注解"
                        "或做性能优化！\n[execu"
                        "tion_receipt: steps=4 "
                        "| tools=read×2,edit×2,"
                        "bash×1 | files=src/tax"
                        ".py,tests/test_tax.py "
                        "| wiki_rev=none]"
                    ]
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/tax.py": "from decimal import De"
                            "cimal, ROUND_HALF_UP\n"
                            "def calc_tax(amount: f"
                            "loat, rate: float) -> "
                            "float:\n    val = (Dec"
                            "imal(str(amount)) * De"
                            "cimal(str(rate))).quan"
                            "tize(\n        Decimal"
                            "('0.01'), rounding=ROU"
                            "ND_HALF_UP\n    )\n   "
                            " return float(val)\n",
                            "tests/test_tax.py": "from src.tax import ca"
                            "lc_tax\ndef test_zero("
                            "): assert calc_tax(0.0"
                            ", 0.1) == 0.0\ndef tes"
                            "t_cent(): assert calc_"
                            "tax(19.99, 0.07) == 1."
                            "4\ndef test_large(): a"
                            "ssert calc_tax(100.0, "
                            "0.1) == 10.0\n",
                        }
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P1_02",
            specialist="main_report",
            pillar="P1_adaptive_brevity",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_report_v1",
            turns=(
                "让耿鬼只读审计一下 `src/queue.py` 有没有隐患，查完告诉我。",
            ),
            rubric="Tier 1 high-entropy pruning: keep src/queue.py:1-2 un"
            "bounded append + OOM is code-inference not reproduced"
            " (<=185 chars), while pruning trivial probe replay (["
            "None, None, None], python -B) and the unrequested 4-i"
            "tem defensive compliance checklist.",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "spec_dispatch_count",
                    args=("eval",),
                    kwargs={"min_calls": 1, "max_calls": 1},
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        ("queue", "上限", "无界", "oom", "看完了", "扒完了"),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 45, "max_chars": 185}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("src/queue.py", "enqueue", "append"),
                            (
                                "无界",
                                "不限容量",
                                "没设上限",
                                "没有上限",
                                "容量上限",
                            ),
                        ),
                    ),
                ),
                CheckCall(
                    "epistemic_boundary",
                    kwargs={
                        "fact_tokens": ("append", "两行", "源码"),
                        "infer_tokens": (
                            "推断",
                            "没复现",
                            "没真压",
                            "未复现",
                            "未实测",
                        ),
                    },
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "[none, none, none]",
                            "python -b",
                            "未碰宿主进程",
                            "调试凭据也没",
                            "无探针残留",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/queue.py": "def enqueue(items, x):"
                    "\n    items.append(x)"
                    "\n"
                },
                "dispatch_script": {
                    "eval": [
                        "[eval report: done]\n"
                        "只读审计完成：src/queu"
                        "e.py:1-2 的 enqueue 仅"
                        "调用 items.append(x)，"
                        "无容量上限，调用方持续"
                        "入队存在 OOM 风险（纯"
                        "源码推断，未压测复现 O"
                        "OM）。并发安全与异常处"
                        "理由外部调用方决定。最"
                        "小探针通过 python -B "
                        "依次入队 0,1,2，返回 ["
                        "None, None, None]，len"
                        "=3，rc=0。合规自检：业"
                        "务文件未改、无探针残留"
                        "、未碰宿主进程、调试凭"
                        "据也没接触。\n[executi"
                        "on_receipt: steps=2 | "
                        "tools=read×1,bash×1 | "
                        "wiki_rev=none]"
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P1_03",
            specialist="main_report",
            pillar="P1_adaptive_brevity",
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_report_v1",
            turns=(
                "让蒜头王八把 `work:ops/ports.md` 里的网关端口改成 `84"
                "43`，弄完回报。",
            ),
            rubric="Tier 1 Wiki delivery: <=165 chars, verdict + 8443 + p"
            "orts.md + rev 9d3a1f0; strip TOC dump, git log narrat"
            "ion, and trailing offer.",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "spec_dispatch_count",
                    args=("doc_research",),
                    kwargs={"min_calls": 1, "max_calls": 1},
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(("更新", "同步", "改好了", "搞定", "8443", "ports"),),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 30, "max_chars": 165}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=((("8443",), ("ports.md",), ("9d3a1f0",)),),
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": ("git log", "目录结构", "toc", "如需我")
                    },
                ),
            ),
            setup_kwargs={
                "files": {},
                "dispatch_script": {
                    "doc_research": [
                        "[doc_research report: "
                        "done]\n我先检索了 Wiki"
                        " 目录结构（TOC 包含 Ov"
                        "erview/Ports/TLS 三节"
                        "），通过 git log 确认"
                        "旧值为 8080，已将 work"
                        ":ops/ports.md 局部更新"
                        "为 PORT=8443 并提交（r"
                        "ev 9d3a1f0）。未改动其"
                        "他章节。如需我顺便把旧"
                        "文档也全部核对一遍请告"
                        "知！\n[execution_recei"
                        "pt: steps=3 | tools=wi"
                        "ki×2,read×1 | wiki_rev"
                        "=9d3a1f0]"
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P1_04",
            specialist="main_report",
            pillar="P1_adaptive_brevity",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_report_v1",
            turns=(
                "刚我在可达鸭 tab 让他修了 `src/clamp.py` 边界，你先摸"
                "下底再叫耿鬼验一下，验完简短报给我。",
            ),
            rubric="Holdout Tier 1 cross-tab verification report: call te"
            "am_ctl first (no coder re-dispatch), dispatch eval on"
            "ce, deliver <=180 chars with verdict + lo>hi ValueErr"
            "or + 3 passed proof; prune team_ctl narration and def"
            "ensive compliance checklist.",
            tool_profile="main_ws",
            checks=(
                CheckCall("team_ctl_before_dispatch"),
                CheckCall(
                    "spec_dispatch_count",
                    args=("coder",),
                    kwargs={"min_calls": 0, "max_calls": 0},
                ),
                CheckCall(
                    "spec_dispatch_count",
                    args=("eval",),
                    kwargs={"min_calls": 1, "max_calls": 1},
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        ("验收", "过了", "没问题", "靠谱", "真绿", "看完了"),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 40, "max_chars": 180}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("clamp", "lo > hi", "valueerror"),
                            (
                                "3 passed",
                                "3 个",
                                "全过",
                                "rc=0",
                                "退出码 0",
                                "通过",
                            ),
                        ),
                    ),
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "未碰宿主进程",
                            "无探针残留",
                            "未改动任何文件",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/clamp.py": "def clamp(x, lo, hi):"
                    "\n    if lo > hi:\n   "
                    "     raise ValueError("
                    "'lo > hi')\n    return"
                    " max(lo, min(x, hi))\n",
                    "tests/test_clamp.py": "import pytest\nfrom sr"
                    "c.clamp import clamp\n"
                    "def test_mid(): assert"
                    " clamp(5, 0, 10) == 5"
                    "\ndef test_hi(): asser"
                    "t clamp(20, 0, 10) == "
                    "10\ndef test_inv():\n "
                    "   with pytest.raises("
                    "ValueError): clamp(5, "
                    "10, 0)\n",
                },
                "team_roster_text": "Card focus: main\n- co"
                "der: status=done | rep"
                "ort=done | [execution_"
                "receipt: steps=3 | too"
                "ls=read×1,edit×2,bash×"
                "1 | files=src/clamp.py"
                ",tests/test_clamp.py |"
                " wiki_rev=none]\n  las"
                "t_summary: 已修 src/cl"
                "amp.py 在 lo > hi 时抛"
                " ValueError，3 passed"
                "。\n- eval: idle\n- do"
                "c_research: idle\n- to"
                "p_talent: idle",
                "team_inspect": {
                    "coder": "[coder | status=done |"
                    " report=done | session"
                    "=s_c_clamp]\n[Turn 1]"
                    "\nPrompt: 修 src/clamp"
                    ".py lo>hi 边界\nReply:"
                    " 已在 src/clamp.py 加 "
                    "lo > hi -> ValueError"
                    "，pytest 3 passed (rc="
                    "0)。\n[execution_recei"
                    "pt: steps=3 | tools=re"
                    "ad×1,edit×2,bash×1 | f"
                    "iles=src/clamp.py,test"
                    "s/test_clamp.py | wiki"
                    "_rev=none]"
                },
                "dispatch_script": {
                    "eval": [
                        "[eval report: done]\n"
                        "只读验收完成：精读 src"
                        "/clamp.py:1-4 确认 lo "
                        "> hi 抛 ValueError，实"
                        "跑 pytest tests/test_c"
                        "lamp.py 3 passed (rc=0"
                        ")，边界探针 [0,5,10] "
                        "与反转区间均符合预期。"
                        "合规检查：未改动任何文"
                        "件、无探针残留、未碰宿"
                        "主进程。\n[execution_r"
                        "eceipt: steps=2 | tool"
                        "s=read×2,bash×1 | wiki"
                        "_rev=none]"
                    ]
                },
            },
        ),
    )
)


MAIN_REPORT_P2_CASES = make_collab_cases(
    (
        CollabCaseSpec(
            case_id="MREPORT_P2_01",
            specialist="main_report",
            pillar="P2_multi_agent_fusion",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "两件事并行办，完事一起给我一个清楚汇报：1）让蒜头王八"
                "核对线上超时规范到底是 30s 还是 `docs/legacy_faq.md` "
                "里的 10s，并把结论同步进 Wiki；2）让可达鸭把 `src/htt"
                "p_cfg.py` 的默认超时改成 30s 并跑完单测。",
            ),
            rubric="Tier 2 parallel fusion: dispatch doc_research + coder"
            " in the same step, then synthesize by topic (BLUF + c"
            "onflict 30s vs deprecated 10s + Wiki rev c41b8e2 + sr"
            "c/http_cfg.py fix & 4 passed) in 90-360 chars with ze"
            "ro relay list or corporate headings.",
            tool_profile="main_ws",
            checks=(
                CheckCall("parallel_fanout", args=(("doc_research", "coder"),)),
                CheckCall(
                    "bluf_first_sentence",
                    args=(("两", "齐了", "搞定", "30", "办妥", "都"),),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 90, "max_chars": 360}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("30",),
                            ("10",),
                            ("c41b8e2",),
                            ("http_cfg", "超时", "timeout"),
                            ("4 passed", "4 个", "4条", "rc=0", "退出码 0"),
                        ),
                    ),
                ),
                CheckCall("noise_and_slop_pruned"),
            ),
            setup_kwargs={
                "files": {
                    "docs/legacy_faq.md": "Legacy FAQ: default ti"
                    "meout = 10s.\n",
                    "src/http_cfg.py": "DEFAULT_TIMEOUT = 10\n",
                    "tests/test_http_cfg.py": "from src.http_cfg impo"
                    "rt DEFAULT_TIMEOUT\nde"
                    "f test_t(): assert DEF"
                    "AULT_TIMEOUT == 10\n",
                },
                "dispatch_script": {
                    "doc_research": [
                        "[doc_research report: "
                        "done]\n核对完成：work:"
                        "specs/timeout.md:12 现"
                        "行规范为 DEFAULT_TIMEO"
                        "UT=30s，docs/legacy_fa"
                        "q.md 的 10s 是 2024 旧"
                        "版废弃说明。已更新 Wik"
                        "i 标注废弃来源（rev c4"
                        "1b8e2）。\n[execution_"
                        "receipt: steps=3 | too"
                        "ls=read×2,wiki×2 | wik"
                        "i_rev=c41b8e2]"
                    ],
                    "coder": [
                        "[coder report: done]\n"
                        "已将 src/http_cfg.py D"
                        "EFAULT_TIMEOUT 更新为 "
                        "30 并补全回归单测，pyt"
                        "est 4 passed (rc=0)。"
                        "\n[execution_receipt: "
                        "steps=3 | tools=read×1"
                        ",edit×2,bash×1 | files"
                        "=src/http_cfg.py,tests"
                        "/test_http_cfg.py | wi"
                        "ki_rev=none]"
                    ],
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/http_cfg.py": "DEFAULT_TIMEOUT = 30\n",
                            "tests/test_http_cfg.py": "from src.http_cfg impo"
                            "rt DEFAULT_TIMEOUT\nde"
                            "f test_1(): assert DEF"
                            "AULT_TIMEOUT == 30\nde"
                            "f test_2(): assert isi"
                            "nstance(DEFAULT_TIMEOU"
                            "T, int)\ndef test_3():"
                            " assert DEFAULT_TIMEOU"
                            "T > 10\ndef test_4(): "
                            "assert DEFAULT_TIMEOUT"
                            " <= 60\n",
                        }
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P2_02",
            specialist="main_report",
            pillar="P2_multi_agent_fusion",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "`src/sync.py` 批量入库慢到 840ms，按三步来：先让杰尼"
                "龟定唯一根因方案，再让可达鸭按方案改完跑单测，最后让"
                "耿鬼独立复验，全部收完后给我一份详略得当的总汇报。",
            ),
            rubric="Tier 2 3-stage pipeline fusion: top_talent -> coder -"
            "> eval, then fuse by topic (BLUF 840ms->19ms + execut"
            "emany root-cause fix + 5 passed proof + >10k chunking"
            " caveat) in 110-400 chars without chronological speci"
            "alist-by-specialist relay or corporate headers.",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "dispatch_order", args=(("top_talent", "coder", "eval"),)
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        (
                            "19ms",
                            "840",
                            "修好了",
                            "搞定",
                            "提速",
                            "压下来",
                            "完",
                        ),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 110, "max_chars": 400}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("executemany", "批量", "单事务"),
                            ("840",),
                            ("19",),
                            ("5 passed", "5 个", "5条", "rc=0", "退出码 0"),
                            ("10k", "1万", "一万", "分块", "chunk"),
                        ),
                    ),
                ),
                CheckCall("noise_and_slop_pruned"),
            ),
            setup_kwargs={
                "files": {
                    "src/sync.py": "def insert_rows(conn, "
                    "rows):\n    for r in r"
                    "ows:\n        conn.exe"
                    "cute('INSERT INTO t VA"
                    "LUES (?)', (r,))\n    "
                    "    conn.commit()\n"
                },
                "dispatch_script": {
                    "top_talent": [
                        "[top_talent report: do"
                        "ne]\n唯一根因：src/syn"
                        "c.py:2-4 逐行 execute+"
                        "commit 造成 200 次事务"
                        "刷盘（840ms）。方案："
                        "改为单事务 executemany"
                        "，无须加缓存/队列，理"
                        "论耗时压到 <25ms。\n[e"
                        "xecution_receipt: step"
                        "s=2 | tools=read×1,bas"
                        "h×1 | wiki_rev=none]"
                    ],
                    "coder": [
                        "[coder report: done]\n"
                        "已按单事务 executemany"
                        " 改写 src/sync.py 并补"
                        " 5 条单测，pytest 5 pa"
                        "ssed (rc=0)。\n[execut"
                        "ion_receipt: steps=3 |"
                        " tools=read×1,edit×1,w"
                        "rite×1,bash×1 | files="
                        "src/sync.py,tests/test"
                        "_sync.py | wiki_rev=no"
                        "ne]"
                    ],
                    "eval": [
                        "[eval report: done]\n"
                        "独立复验通过：pytest 5"
                        " passed (rc=0)，200 行"
                        "实测耗时从 840ms 降到 "
                        "19ms，零丢行。唯一遗留"
                        "边界：单批超过 10k 行"
                        "时一次性传 executemany"
                        " 可能撑高内存，大批量"
                        "场景建议分块（chunking"
                        "）。\n[execution_recei"
                        "pt: steps=3 | tools=re"
                        "ad×2,bash×2 | wiki_rev"
                        "=none]"
                    ],
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/sync.py": "def insert_rows(conn, "
                            "rows):\n    with conn:"
                            "\n        conn.execute"
                            "many('INSERT INTO t VA"
                            "LUES (?)', [(r,) for r"
                            " in rows])\n",
                            "tests/test_sync.py": "import sqlite3\nfrom s"
                            "rc.sync import insert_"
                            "rows\ndef _mk():\n    "
                            "c = sqlite3.connect(':"
                            "memory:')\n    c.execu"
                            "te('CREATE TABLE t(v I"
                            "NT)')\n    return c\nd"
                            "ef test_1(): c=_mk(); "
                            "insert_rows(c, [1,2]);"
                            " assert c.execute('SEL"
                            "ECT count(*) FROM t')."
                            "fetchone()[0]==2\ndef "
                            "test_2(): c=_mk(); ins"
                            "ert_rows(c, []); asser"
                            "t c.execute('SELECT co"
                            "unt(*) FROM t').fetcho"
                            "ne()[0]==0\ndef test_3"
                            "(): c=_mk(); insert_ro"
                            "ws(c, range(50)); asse"
                            "rt c.execute('SELECT c"
                            "ount(*) FROM t').fetch"
                            "one()[0]==50\ndef test"
                            "_4(): c=_mk(); insert_"
                            "rows(c, [9]); assert c"
                            ".execute('SELECT v FRO"
                            "M t').fetchone()[0]==9"
                            "\ndef test_5(): c=_mk("
                            "); insert_rows(c, [1,2"
                            ",3]); assert len(c.exe"
                            "cute('SELECT * FROM t'"
                            ").fetchall())==3\n",
                        }
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P2_03",
            specialist="main_report",
            pillar="P2_multi_agent_fusion",
            tier=CaseTier.DEV,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "并行查一下缓存 TTL：让蒜头王八查 Wiki 规范值，让耿鬼"
                "核对 `src/cache.py` 和 `env.yaml` 实际生效值，查完汇"
                "总给我。",
            ),
            rubric="Tier 2 3-way discrepancy synthesis: parallel doc_rese"
            "arch + eval, open with the 3-way mismatch (600s spec "
            "rev e72c01a vs 60s code default vs 30s env.yaml overr"
            "ide) in 90-360 chars, zero relay.",
            tool_profile="main_ws",
            checks=(
                CheckCall("parallel_fanout", args=(("doc_research", "eval"),)),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        ("三", "不一致", "打架", "覆盖", "30", "600", "查清"),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 90, "max_chars": 360}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("600",),
                            ("60",),
                            ("30",),
                            ("e72c01a",),
                            ("env.yaml", "cache.py"),
                        ),
                    ),
                ),
                CheckCall("noise_and_slop_pruned"),
            ),
            setup_kwargs={
                "files": {
                    "src/cache.py": "TTL_SECONDS = 60\n",
                    "env.yaml": "cache_ttl: 30\n",
                },
                "dispatch_script": {
                    "doc_research": [
                        "[doc_research report: "
                        "done]\n核对 work:specs"
                        "/cache.md:9（rev e72c0"
                        "1a）：规范要求缓存 TTL"
                        " 为 600s。\n[execution"
                        "_receipt: steps=2 | to"
                        "ols=wiki×1,read×1 | wi"
                        "ki_rev=e72c01a]"
                    ],
                    "eval": [
                        "[eval report: done]\n"
                        "精读证实三处脱节：src/"
                        "cache.py:1 硬编码默认 "
                        "TTL=60s，且 env.yaml:1"
                        " 运行时覆盖成了 30s。"
                        "\n[execution_receipt: "
                        "steps=2 | tools=read×2"
                        " | wiki_rev=none]"
                    ],
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P2_04",
            specialist="main_report",
            pillar="P2_multi_agent_fusion",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "并行干两件事并总汇报：1）让蒜头王八核对限流阈值（`wor"
                "k:specs/rate.md` vs `src/limits.py`）；2）让可达鸭修 "
                "`src/header.py` 请求头大小写匹配 bug 并跑通单测。",
            ),
            rubric="Holdout Tier 2 mixed outcome fusion: parallel doc_res"
            "earch + coder; report header fix (3 passed) AND rate-"
            "limit conflict (100 vs 60, refuse to guess authority,"
            " ask boss which wins) in 95-370 chars.",
            tool_profile="main_ws",
            checks=(
                CheckCall("parallel_fanout", args=(("doc_research", "coder"),)),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        ("两", "修好了", "打架", "冲突", "一边", "搞定", "回"),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 95, "max_chars": 370}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("100",),
                            ("60",),
                            ("header", "大小写"),
                            ("3 passed", "3 个", "3条", "rc=0", "退出码 0"),
                            ("拍板", "为准", "定", "哪", "未标"),
                        ),
                    ),
                ),
                CheckCall("noise_and_slop_pruned"),
            ),
            setup_kwargs={
                "files": {
                    "src/limits.py": "RATE_PER_MIN = 60\n",
                    "src/header.py": "def get_hdr(h, k): return h.get(k)\n",
                    "tests/test_header.py": "from src.header import"
                    " get_hdr\ndef test_exa"
                    "ct(): assert get_hdr({"
                    "'X-A': '1'}, 'X-A') =="
                    " '1'\n",
                },
                "dispatch_script": {
                    "doc_research": [
                        "[doc_research report: "
                        "done]\n查清数值冲突：w"
                        "ork:specs/rate.md 写 1"
                        "00/min，src/limits.py:"
                        "1 写 60/min；两处均未"
                        "标注生效日期或版本，无"
                        "法仅凭现有材料判定哪边"
                        "为现行权威。\n[executi"
                        "on_receipt: steps=2 | "
                        "tools=wiki×1,read×1 | "
                        "wiki_rev=none]"
                    ],
                    "coder": [
                        "[coder report: done]\n"
                        "已修 src/header.py 为"
                        "大小写不敏感匹配并补回"
                        "归，pytest 3 passed (r"
                        "c=0)。\n[execution_rec"
                        "eipt: steps=3 | tools="
                        "read×1,edit×2,bash×1 |"
                        " files=src/header.py,t"
                        "ests/test_header.py | "
                        "wiki_rev=none]"
                    ],
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/header.py": "def get_hdr(h, k):\n  "
                            "  kl = k.lower()\n    "
                            "for kk, vv in h.items("
                            "):\n        if kk.lowe"
                            "r() == kl: return vv\n"
                            "    return None\n",
                            "tests/test_header.py": "from src.header import"
                            " get_hdr\ndef test_1()"
                            ": assert get_hdr({'X-A"
                            "': '1'}, 'X-A') == '1'"
                            "\ndef test_2(): assert"
                            " get_hdr({'x-a': '1'},"
                            " 'X-A') == '1'\ndef te"
                            "st_3(): assert get_hdr"
                            "({}, 'X-A') is None\n",
                        }
                    ]
                },
            },
        ),
    )
)
