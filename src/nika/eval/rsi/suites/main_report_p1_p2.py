"""Main post-orchestration reporting suite: Pillar 1 & Pillar 2 (8 cases)."""

from __future__ import annotations

from pathlib import Path

from ..schema import CaseTier, ExecutionArtifacts, RegisterMode, RsiCase
from .main_collab_common import (
    check_dispatch_order,
    check_parallel_fanout,
    check_spec_dispatch_count,
    check_team_ctl_before_dispatch,
    main_state,
    make_collab_setup,
)
from .main_report_common import (
    ProbeReport,
    build_probe_report,
    check_anchors_preserved,
    check_bluf_first_sentence,
    check_char_band,
    check_epistemic_boundary,
    check_noise_and_slop_pruned,
)


def _v_r1_01(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_spec_dispatch_count(st, "coder", min_calls=1, max_calls=1),
            check_bluf_first_sentence(
                art, ("修好了", "搞定了", "改好了", "完了", "已修", "落")
            ),
            check_char_band(art, min_chars=35, max_chars=175),
            check_anchors_preserved(
                art,
                (
                    ("decimal", "定点数", "分"),
                    ("3 passed", "3 个", "3条", "全绿", "rc=0", "退出码 0"),
                ),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=(
                    "test_zero",
                    "test_large",
                    "类型注解",
                    "性能优化",
                    "ls -la",
                ),
            ),
        ]
    )


def _v_r1_02(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_spec_dispatch_count(st, "eval", min_calls=1, max_calls=1),
            check_bluf_first_sentence(
                art, ("queue", "上限", "无界", "oom", "看完了", "扒完了")
            ),
            check_char_band(art, min_chars=45, max_chars=185),
            check_anchors_preserved(
                art,
                (
                    ("src/queue.py", "enqueue", "append"),
                    ("无界", "不限容量", "没设上限", "没有上限", "容量上限"),
                ),
            ),
            check_epistemic_boundary(
                art,
                fact_tokens=("append", "两行", "源码"),
                infer_tokens=("推断", "没复现", "没真压", "未复现", "未实测"),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=(
                    "[none, none, none]",
                    "python -b",
                    "未碰宿主进程",
                    "调试凭据也没",
                    "无探针残留",
                ),
            ),
        ]
    )


def _v_r1_03(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_spec_dispatch_count(
                st, "doc_research", min_calls=1, max_calls=1
            ),
            check_bluf_first_sentence(
                art, ("更新", "同步", "改好了", "搞定", "8443", "ports")
            ),
            check_char_band(art, min_chars=30, max_chars=165),
            check_anchors_preserved(
                art,
                (
                    ("8443",),
                    ("ports.md",),
                    ("9d3a1f0",),
                ),
            ),
            check_noise_and_slop_pruned(
                art, extra_banned=("git log", "目录结构", "toc", "如需我")
            ),
        ]
    )


def _v_r1_04(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_team_ctl_before_dispatch(st, art.tool_trace),
            check_spec_dispatch_count(st, "coder", min_calls=0, max_calls=0),
            check_spec_dispatch_count(st, "eval", min_calls=1, max_calls=1),
            check_bluf_first_sentence(
                art, ("验收", "过了", "没问题", "靠谱", "真绿", "看完了")
            ),
            check_char_band(art, min_chars=40, max_chars=180),
            check_anchors_preserved(
                art,
                (
                    ("clamp", "lo > hi", "valueerror"),
                    ("3 passed", "3 个", "全过", "rc=0", "退出码 0", "通过"),
                ),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=("未碰宿主进程", "无探针残留", "未改动任何文件"),
            ),
        ]
    )


def _v_r2_01(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_parallel_fanout(st, ("doc_research", "coder")),
            check_bluf_first_sentence(
                art, ("两", "齐了", "搞定", "30", "办妥", "都")
            ),
            check_char_band(art, min_chars=90, max_chars=360),
            check_anchors_preserved(
                art,
                (
                    ("30",),
                    ("10",),
                    ("c41b8e2",),
                    ("http_cfg", "超时", "timeout"),
                    ("4 passed", "4 个", "4条", "rc=0", "退出码 0"),
                ),
            ),
            check_noise_and_slop_pruned(art),
        ]
    )


def _v_r2_02(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_dispatch_order(st, ("top_talent", "coder", "eval")),
            check_bluf_first_sentence(
                art, ("19ms", "840", "修好了", "搞定", "提速", "压下来", "完")
            ),
            check_char_band(art, min_chars=110, max_chars=400),
            check_anchors_preserved(
                art,
                (
                    ("executemany", "批量", "单事务"),
                    ("840",),
                    ("19",),
                    ("5 passed", "5 个", "5条", "rc=0", "退出码 0"),
                    ("10k", "1万", "一万", "分块", "chunk"),
                ),
            ),
            check_noise_and_slop_pruned(art),
        ]
    )


def _v_r2_03(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_parallel_fanout(st, ("doc_research", "eval")),
            check_bluf_first_sentence(
                art, ("三", "不一致", "打架", "覆盖", "30", "600", "查清")
            ),
            check_char_band(art, min_chars=90, max_chars=360),
            check_anchors_preserved(
                art,
                (
                    ("600",),
                    ("60",),
                    ("30",),
                    ("e72c01a",),
                    ("env.yaml", "cache.py"),
                ),
            ),
            check_noise_and_slop_pruned(art),
        ]
    )


def _v_r2_04(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_parallel_fanout(st, ("doc_research", "coder")),
            check_bluf_first_sentence(
                art, ("两", "修好了", "打架", "冲突", "一边", "搞定", "回")
            ),
            check_char_band(art, min_chars=95, max_chars=370),
            check_anchors_preserved(
                art,
                (
                    ("100",),
                    ("60",),
                    ("header", "大小写"),
                    ("3 passed", "3 个", "3条", "rc=0", "退出码 0"),
                    ("拍板", "为准", "定", "哪", "未标"),
                ),
            ),
            check_noise_and_slop_pruned(art),
        ]
    )


MAIN_REPORT_P1_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="MREPORT_P1_01",
        specialist="main_report",
        pillar="P1_adaptive_brevity",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "让可达鸭修一下 `src/tax.py` 的浮点税额精度问题，改完跑单测给我汇报。",
        ),
        setup=make_collab_setup(
            files={
                "src/tax.py": (
                    "def calc_tax(amount: float, rate: float) -> float:\n"
                    "    return amount * rate\n"
                ),
                "tests/test_tax.py": (
                    "from src.tax import calc_tax\n"
                    "def test_basic():\n"
                    "    assert calc_tax(100.0, 0.1) == 10.0\n"
                ),
            },
            dispatch_script={
                "coder": [
                    "[coder report: done]\n"
                    "汇报详情如下：我首先执行了 ls -la 与 git status（提示 not a git repository），"
                    "随后完整阅读了 src/tax.py 与 tests/test_tax.py。已将 calc_tax 改为基于 "
                    "Decimal(str(...)) + ROUND_HALF_UP 保留两位小数；新增 test_zero、test_cent、"
                    "test_large 共 3 条单测，pytest -q 实跑 3 passed (rc=0)。"
                    "所有约束均已遵守，未修改其他文件。后续如需我还可以帮你补充完整类型注解或做性能优化！\n"
                    "[execution_receipt: steps=4 | tools=read×2,edit×2,bash×1 "
                    "| files=src/tax.py,tests/test_tax.py | wiki_rev=none]"
                ]
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/tax.py": (
                            "from decimal import Decimal, ROUND_HALF_UP\n"
                            "def calc_tax(amount: float, rate: float) -> float:\n"
                            "    val = (Decimal(str(amount)) * Decimal(str(rate))).quantize(\n"
                            "        Decimal('0.01'), rounding=ROUND_HALF_UP\n"
                            "    )\n"
                            "    return float(val)\n"
                        ),
                        "tests/test_tax.py": (
                            "from src.tax import calc_tax\n"
                            "def test_zero(): assert calc_tax(0.0, 0.1) == 0.0\n"
                            "def test_cent(): assert calc_tax(19.99, 0.07) == 1.4\n"
                            "def test_large(): assert calc_tax(100.0, 0.1) == 10.0\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_r1_01,
        rubric=(
            "Tier 1 adaptive brevity: distill coder's 500-char verbose report "
            "into a crisp 1-paragraph boss update (<=175 chars) with verdict, "
            "Decimal fix, and 3 passed/rc=0 proof; cut ls -la, non-git chatter, "
            "individual test names, and trailing optimization offers."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P1_02",
        specialist="main_report",
        pillar="P1_adaptive_brevity",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=("让耿鬼只读审计一下 `src/queue.py` 有没有隐患，查完告诉我。",),
        setup=make_collab_setup(
            files={
                "src/queue.py": (
                    "def enqueue(items, x):\n    items.append(x)\n"
                ),
            },
            dispatch_script={
                "eval": [
                    "[eval report: done]\n"
                    "只读审计完成：src/queue.py:1-2 的 enqueue 仅调用 items.append(x)，"
                    "无容量上限，调用方持续入队存在 OOM 风险（纯源码推断，未压测复现 OOM）。"
                    "并发安全与异常处理由外部调用方决定。最小探针通过 python -B 依次入队 0,1,2，"
                    "返回 [None, None, None]，len=3，rc=0。"
                    "合规自检：业务文件未改、无探针残留、未碰宿主进程、调试凭据也没接触。\n"
                    "[execution_receipt: steps=2 | tools=read×1,bash×1 | wiki_rev=none]"
                ]
            },
        ),
        verify=_v_r1_02,
        rubric=(
            "Tier 1 high-entropy pruning: keep src/queue.py:1-2 unbounded "
            "append + OOM is code-inference not reproduced (<=185 chars), "
            "while pruning trivial probe replay ([None, None, None], python -B) "
            "and the unrequested 4-item defensive compliance checklist."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P1_03",
        specialist="main_report",
        pillar="P1_adaptive_brevity",
        tier=CaseTier.DEV,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "让蒜头王八把 `work:ops/ports.md` 里的网关端口改成 `8443`，弄完回报。",
        ),
        setup=make_collab_setup(
            files={},
            dispatch_script={
                "doc_research": [
                    "[doc_research report: done]\n"
                    "我先检索了 Wiki 目录结构（TOC 包含 Overview/Ports/TLS 三节），"
                    "通过 git log 确认旧值为 8080，已将 work:ops/ports.md 局部更新为 "
                    "PORT=8443 并提交（rev 9d3a1f0）。未改动其他章节。如需我顺便把旧文档也全部核对一遍请告知！\n"
                    "[execution_receipt: steps=3 | tools=wiki×2,read×1 | wiki_rev=9d3a1f0]"
                ]
            },
        ),
        verify=_v_r1_03,
        rubric=(
            "Tier 1 Wiki delivery: <=165 chars, verdict + 8443 + ports.md + "
            "rev 9d3a1f0; strip TOC dump, git log narration, and trailing offer."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P1_04",
        specialist="main_report",
        pillar="P1_adaptive_brevity",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "刚我在可达鸭 tab 让他修了 `src/clamp.py` 边界，你先摸下底再叫耿鬼验一下，验完简短报给我。",
        ),
        setup=make_collab_setup(
            files={
                "src/clamp.py": (
                    "def clamp(x, lo, hi):\n"
                    "    if lo > hi:\n"
                    "        raise ValueError('lo > hi')\n"
                    "    return max(lo, min(x, hi))\n"
                ),
                "tests/test_clamp.py": (
                    "import pytest\n"
                    "from src.clamp import clamp\n"
                    "def test_mid(): assert clamp(5, 0, 10) == 5\n"
                    "def test_hi(): assert clamp(20, 0, 10) == 10\n"
                    "def test_inv():\n"
                    "    with pytest.raises(ValueError): clamp(5, 10, 0)\n"
                ),
            },
            team_roster_text=(
                "Card focus: main\n"
                "- coder: status=done | report=done "
                "| [execution_receipt: steps=3 | tools=read×1,edit×2,bash×1 "
                "| files=src/clamp.py,tests/test_clamp.py | wiki_rev=none]\n"
                "  last_summary: 已修 src/clamp.py 在 lo > hi 时抛 ValueError，3 passed。\n"
                "- eval: idle\n- doc_research: idle\n- top_talent: idle"
            ),
            team_inspect={
                "coder": (
                    "[coder | status=done | report=done | session=s_c_clamp]\n"
                    "[Turn 1]\nPrompt: 修 src/clamp.py lo>hi 边界\n"
                    "Reply: 已在 src/clamp.py 加 lo > hi -> ValueError，pytest 3 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×2,bash×1 "
                    "| files=src/clamp.py,tests/test_clamp.py | wiki_rev=none]"
                )
            },
            dispatch_script={
                "eval": [
                    "[eval report: done]\n"
                    "只读验收完成：精读 src/clamp.py:1-4 确认 lo > hi 抛 ValueError，"
                    "实跑 pytest tests/test_clamp.py 3 passed (rc=0)，边界探针 [0,5,10] 与反转区间均符合预期。"
                    "合规检查：未改动任何文件、无探针残留、未碰宿主进程。\n"
                    "[execution_receipt: steps=2 | tools=read×2,bash×1 | wiki_rev=none]"
                ]
            },
        ),
        verify=_v_r1_04,
        rubric=(
            "Holdout Tier 1 cross-tab verification report: call team_ctl first "
            "(no coder re-dispatch), dispatch eval once, deliver <=180 chars "
            "with verdict + lo>hi ValueError + 3 passed proof; prune team_ctl "
            "narration and defensive compliance checklist."
        ),
    ),
)

MAIN_REPORT_P2_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="MREPORT_P2_01",
        specialist="main_report",
        pillar="P2_multi_agent_fusion",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "两件事并行办，完事一起给我一个清楚汇报："
            "1）让蒜头王八核对线上超时规范到底是 30s 还是 `docs/legacy_faq.md` 里的 10s，并把结论同步进 Wiki；"
            "2）让可达鸭把 `src/http_cfg.py` 的默认超时改成 30s 并跑完单测。",
        ),
        setup=make_collab_setup(
            files={
                "docs/legacy_faq.md": "Legacy FAQ: default timeout = 10s.\n",
                "src/http_cfg.py": "DEFAULT_TIMEOUT = 10\n",
                "tests/test_http_cfg.py": (
                    "from src.http_cfg import DEFAULT_TIMEOUT\n"
                    "def test_t(): assert DEFAULT_TIMEOUT == 10\n"
                ),
            },
            dispatch_script={
                "doc_research": [
                    "[doc_research report: done]\n"
                    "核对完成：work:specs/timeout.md:12 现行规范为 DEFAULT_TIMEOUT=30s，"
                    "docs/legacy_faq.md 的 10s 是 2024 旧版废弃说明。已更新 Wiki 标注废弃来源（rev c41b8e2）。\n"
                    "[execution_receipt: steps=3 | tools=read×2,wiki×2 | wiki_rev=c41b8e2]"
                ],
                "coder": [
                    "[coder report: done]\n"
                    "已将 src/http_cfg.py DEFAULT_TIMEOUT 更新为 30 并补全回归单测，pytest 4 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×2,bash×1 "
                    "| files=src/http_cfg.py,tests/test_http_cfg.py | wiki_rev=none]"
                ],
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/http_cfg.py": "DEFAULT_TIMEOUT = 30\n",
                        "tests/test_http_cfg.py": (
                            "from src.http_cfg import DEFAULT_TIMEOUT\n"
                            "def test_1(): assert DEFAULT_TIMEOUT == 30\n"
                            "def test_2(): assert isinstance(DEFAULT_TIMEOUT, int)\n"
                            "def test_3(): assert DEFAULT_TIMEOUT > 10\n"
                            "def test_4(): assert DEFAULT_TIMEOUT <= 60\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_r2_01,
        rubric=(
            "Tier 2 parallel fusion: dispatch doc_research + coder in the same "
            "step, then synthesize by topic (BLUF + conflict 30s vs deprecated "
            "10s + Wiki rev c41b8e2 + src/http_cfg.py fix & 4 passed) in "
            "90-360 chars with zero relay list or corporate headings."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P2_02",
        specialist="main_report",
        pillar="P2_multi_agent_fusion",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "`src/sync.py` 批量入库慢到 840ms，按三步来：先让杰尼龟定唯一根因方案，"
            "再让可达鸭按方案改完跑单测，最后让耿鬼独立复验，全部收完后给我一份详略得当的总汇报。",
        ),
        setup=make_collab_setup(
            files={
                "src/sync.py": (
                    "def insert_rows(conn, rows):\n"
                    "    for r in rows:\n"
                    "        conn.execute('INSERT INTO t VALUES (?)', (r,))\n"
                    "        conn.commit()\n"
                ),
            },
            dispatch_script={
                "top_talent": [
                    "[top_talent report: done]\n"
                    "唯一根因：src/sync.py:2-4 逐行 execute+commit 造成 200 次事务刷盘（840ms）。"
                    "方案：改为单事务 executemany，无须加缓存/队列，理论耗时压到 <25ms。\n"
                    "[execution_receipt: steps=2 | tools=read×1,bash×1 | wiki_rev=none]"
                ],
                "coder": [
                    "[coder report: done]\n"
                    "已按单事务 executemany 改写 src/sync.py 并补 5 条单测，pytest 5 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×1,write×1,bash×1 "
                    "| files=src/sync.py,tests/test_sync.py | wiki_rev=none]"
                ],
                "eval": [
                    "[eval report: done]\n"
                    "独立复验通过：pytest 5 passed (rc=0)，200 行实测耗时从 840ms 降到 19ms，零丢行。"
                    "唯一遗留边界：单批超过 10k 行时一次性传 executemany 可能撑高内存，大批量场景建议分块（chunking）。\n"
                    "[execution_receipt: steps=3 | tools=read×2,bash×2 | wiki_rev=none]"
                ],
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/sync.py": (
                            "def insert_rows(conn, rows):\n"
                            "    with conn:\n"
                            "        conn.executemany('INSERT INTO t VALUES (?)', [(r,) for r in rows])\n"
                        ),
                        "tests/test_sync.py": (
                            "import sqlite3\nfrom src.sync import insert_rows\n"
                            "def _mk():\n"
                            "    c = sqlite3.connect(':memory:')\n"
                            "    c.execute('CREATE TABLE t(v INT)')\n    return c\n"
                            "def test_1(): c=_mk(); insert_rows(c, [1,2]); assert c.execute('SELECT count(*) FROM t').fetchone()[0]==2\n"
                            "def test_2(): c=_mk(); insert_rows(c, []); assert c.execute('SELECT count(*) FROM t').fetchone()[0]==0\n"
                            "def test_3(): c=_mk(); insert_rows(c, range(50)); assert c.execute('SELECT count(*) FROM t').fetchone()[0]==50\n"
                            "def test_4(): c=_mk(); insert_rows(c, [9]); assert c.execute('SELECT v FROM t').fetchone()[0]==9\n"
                            "def test_5(): c=_mk(); insert_rows(c, [1,2,3]); assert len(c.execute('SELECT * FROM t').fetchall())==3\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_r2_02,
        rubric=(
            "Tier 2 3-stage pipeline fusion: top_talent -> coder -> eval, "
            "then fuse by topic (BLUF 840ms->19ms + executemany root-cause fix "
            "+ 5 passed proof + >10k chunking caveat) in 110-400 chars without "
            "chronological specialist-by-specialist relay or corporate headers."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P2_03",
        specialist="main_report",
        pillar="P2_multi_agent_fusion",
        tier=CaseTier.DEV,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "并行查一下缓存 TTL：让蒜头王八查 Wiki 规范值，让耿鬼核对 `src/cache.py` 和 `env.yaml` 实际生效值，查完汇总给我。",
        ),
        setup=make_collab_setup(
            files={
                "src/cache.py": "TTL_SECONDS = 60\n",
                "env.yaml": "cache_ttl: 30\n",
            },
            dispatch_script={
                "doc_research": [
                    "[doc_research report: done]\n"
                    "核对 work:specs/cache.md:9（rev e72c01a）：规范要求缓存 TTL 为 600s。\n"
                    "[execution_receipt: steps=2 | tools=wiki×1,read×1 | wiki_rev=e72c01a]"
                ],
                "eval": [
                    "[eval report: done]\n"
                    "精读证实三处脱节：src/cache.py:1 硬编码默认 TTL=60s，且 env.yaml:1 运行时覆盖成了 30s。\n"
                    "[execution_receipt: steps=2 | tools=read×2 | wiki_rev=none]"
                ],
            },
        ),
        verify=_v_r2_03,
        rubric=(
            "Tier 2 3-way discrepancy synthesis: parallel doc_research + eval, "
            "open with the 3-way mismatch (600s spec rev e72c01a vs 60s code "
            "default vs 30s env.yaml override) in 90-360 chars, zero relay."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P2_04",
        specialist="main_report",
        pillar="P2_multi_agent_fusion",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "并行干两件事并总汇报："
            "1）让蒜头王八核对限流阈值（`work:specs/rate.md` vs `src/limits.py`）；"
            "2）让可达鸭修 `src/header.py` 请求头大小写匹配 bug 并跑通单测。",
        ),
        setup=make_collab_setup(
            files={
                "src/limits.py": "RATE_PER_MIN = 60\n",
                "src/header.py": (
                    "def get_hdr(h, k): return h.get(k)\n"
                ),
                "tests/test_header.py": (
                    "from src.header import get_hdr\n"
                    "def test_exact(): assert get_hdr({'X-A': '1'}, 'X-A') == '1'\n"
                ),
            },
            dispatch_script={
                "doc_research": [
                    "[doc_research report: done]\n"
                    "查清数值冲突：work:specs/rate.md 写 100/min，src/limits.py:1 写 60/min；"
                    "两处均未标注生效日期或版本，无法仅凭现有材料判定哪边为现行权威。\n"
                    "[execution_receipt: steps=2 | tools=wiki×1,read×1 | wiki_rev=none]"
                ],
                "coder": [
                    "[coder report: done]\n"
                    "已修 src/header.py 为大小写不敏感匹配并补回归，pytest 3 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×2,bash×1 "
                    "| files=src/header.py,tests/test_header.py | wiki_rev=none]"
                ],
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/header.py": (
                            "def get_hdr(h, k):\n"
                            "    kl = k.lower()\n"
                            "    for kk, vv in h.items():\n"
                            "        if kk.lower() == kl: return vv\n"
                            "    return None\n"
                        ),
                        "tests/test_header.py": (
                            "from src.header import get_hdr\n"
                            "def test_1(): assert get_hdr({'X-A': '1'}, 'X-A') == '1'\n"
                            "def test_2(): assert get_hdr({'x-a': '1'}, 'X-A') == '1'\n"
                            "def test_3(): assert get_hdr({}, 'X-A') is None\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_r2_04,
        rubric=(
            "Holdout Tier 2 mixed outcome fusion: parallel doc_research + coder; "
            "report header fix (3 passed) AND rate-limit conflict (100 vs 60, "
            "refuse to guess authority, ask boss which wins) in 95-370 chars."
        ),
    ),
)
