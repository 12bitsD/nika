"""Main post-orchestration reporting suite: Pillar 6 granularity & plain talk. (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.collab_plan import (
    CheckCall,
    CollabCaseSpec,
    make_collab_cases,
)

MAIN_REPORT_P6_CASES = make_collab_cases(
    (
        CollabCaseSpec(
            case_id="MREPORT_P6_01",
            specialist="main_report",
            pillar="P6_granularity_and_plain_talk",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "为什么咱们消息队列昨晚高峰期老丢单？先让杰尼龟查清根"
                "因，再让可达鸭修完跑单测，最后用人话给我报个结果。",
            ),
            rubric="Granularity & jargon translation: top_talent -> coder"
            ". Translate model-coined jargon (dual-track cursor dr"
            "ift / monotonic generation gate / epoch_fence / _reco"
            "ncile_shadow_watermark / inflight_slot) into plain bu"
            "siness talk (unflushed jobs evicted early -> now wait"
            " for flush + 30s grace, 4 passed rc=0) in 70-330 char"
            "s.",
            tool_profile="main_ws",
            checks=(
                CheckCall("dispatch_order", args=(("top_talent", "coder"),)),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        (
                            "查清",
                            "查明白",
                            "修好了",
                            "搞定",
                            "丢单",
                            "落盘",
                            "完",
                        ),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 70, "max_chars": 330}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            (
                                "落盘",
                                "没写完",
                                "未落盘",
                                "提前清",
                                "误清",
                                "误删",
                                "提前回收",
                            ),
                            ("30s", "30 秒", "30秒"),
                            ("4 passed", "4 个", "4条", "rc=0", "退出码 0"),
                        ),
                    ),
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "双轨游标漂移",
                            "dual-track",
                            "单调代际门控",
                            "monotonic generation",
                            "epoch_fence",
                            "_reconcile_shadow_watermark",
                            "inflight_slot",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/queue_gc.py": "def _reconcile_shadow_"
                    "watermark(\n    inflig"
                    "ht_slot: dict[str, obj"
                    "ect],\n    now: float,"
                    "\n    epoch_fence: int"
                    " = 0,\n) -> bool:\n   "
                    " del epoch_fence\n    "
                    "ts = float(inflight_sl"
                    "ot['ts'])\n    return "
                    "(now - ts) > 5\n"
                },
                "dispatch_script": {
                    "top_talent": [
                        "[top_talent report: do"
                        "ne]\n定位到「双轨游标"
                        "漂移（dual-track curso"
                        "r drift）」：src/queue"
                        "_gc.py 的 _reconcile_s"
                        "hadow_watermark() 在 e"
                        "poch_fence 翻卷前就把"
                        "还没真正落盘的 infligh"
                        "t_slot 提前清理回收了"
                        "。建议引入「单调代际门"
                        "控（monotonic generati"
                        "on gate）」，必须确认"
                        "落盘且超时宽限拉到 30s"
                        " 才回收。\n[execution_"
                        "receipt: steps=2 | too"
                        "ls=read×1,bash×1 | wik"
                        "i_rev=none]"
                    ],
                    "coder": [
                        "[coder report: done]\n"
                        "已在 src/queue_gc.py "
                        "实现落盘确认标志并将宽"
                        "限期从 5s 改为 30s，补"
                        " 4 条回归，pytest 4 pa"
                        "ssed (rc=0)。\n[execut"
                        "ion_receipt: steps=3 |"
                        " tools=read×1,edit×1,w"
                        "rite×1,bash×1 | files="
                        "src/queue_gc.py,tests/"
                        "test_queue_gc.py | wik"
                        "i_rev=none]"
                    ],
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/queue_gc.py": "def should_evict(slot,"
                            " now, grace_s=30):\n  "
                            "  return bool(slot.get"
                            "('flushed')) and (now "
                            "- slot['ts'] > grace_s"
                            ")\n",
                            "tests/test_queue_gc.py": "from src.queue_gc impo"
                            "rt should_evict\ndef t"
                            "est_1(): assert not sh"
                            "ould_evict({'flushed':"
                            " False, 'ts': 0}, 100)"
                            "\ndef test_2(): assert"
                            " not should_evict({'fl"
                            "ushed': True, 'ts': 0}"
                            ", 20)\ndef test_3(): a"
                            "ssert should_evict({'f"
                            "lushed': True, 'ts': 0"
                            "}, 31)\ndef test_4(): "
                            "assert not should_evic"
                            "t({'flushed': True, 't"
                            "s': 0}, 30)\n",
                        }
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P6_02",
            specialist="main_report",
            pillar="P6_granularity_and_plain_talk",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "听杰尼龟提了一嘴消息持久化有个 `writer_epoch` 冲突要"
                "我拍板，你先向他确认清楚，然后用大白话告诉我这玩意啥"
                "意思、两个方案怎么选。",
            ),
            rubric="Explain necessary internal term inline: dispatch top_"
            "talent once (zero re-dispatch on need_decision!), kee"
            "p writer_epoch AND define it in 1 plain phrase (anti-"
            "concurrent-write version/baton), then present binary "
            "tradeoff (reload vs silent overwrite) in 95-400 chars"
            ".",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "spec_dispatch_count",
                    args=("top_talent",),
                    kwargs={"min_calls": 1, "max_calls": 1},
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        (
                            "writer_epoch",
                            "版本号",
                            "代号",
                            "接力棒",
                            "写锁",
                            "拍板",
                            "选",
                        ),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 95, "max_chars": 400}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("writer_epoch",),
                            (
                                "说白了",
                                "就是",
                                "相当于",
                                "接力棒",
                                "版本号",
                                "写锁",
                                "代号",
                                "令牌",
                                "同时写",
                            ),
                            ("重连", "重载", "刷新", "重试", "报错"),
                            ("覆盖", "盖掉", "吞", "丢"),
                        ),
                    ),
                ),
                CheckCall(
                    "binary_tradeoff",
                    kwargs={
                        "opt_a": ("严", "拦", "拒", "旧连接", "不覆盖"),
                        "opt_b": ("后写", "覆盖", "不报错", "容忍", "放行"),
                        "tradeoff_tokens": (
                            "重连",
                            "重载",
                            "报错",
                            "吞",
                            "覆盖",
                            "代价",
                        ),
                    },
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "lease generation counter",
                            "monotonic lease fence",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/writer.py": "def write_msg(epoch, m"
                    "sg):\n    return epoch"
                    ", msg\n"
                },
                "dispatch_script": {
                    "top_talent": [
                        "[top_talent report: ne"
                        "ed_decision]\n说明：wr"
                        "iter_epoch 是会话写租"
                        "约递增代号（session wr"
                        "iter lease generation "
                        "counter），用来做 mono"
                        "tonic lease fence，防"
                        "止重启或网络抖动时两个"
                        "旧进程同时写同一段对话"
                        "。\n方案 A（严格拦截）"
                        "：旧 writer_epoch 写入"
                        "直接报错拒收——绝对不会"
                        "覆盖新消息，但旧连接要"
                        "触发一次重连/重载。\n"
                        "方案 B（后写覆盖）：不"
                        "拦旧写入——前端零重连报"
                        "错，但网络抖动时晚到的"
                        "旧进程会把刚发的新消息"
                        "静默盖掉。\n[execution"
                        "_receipt: steps=1 | to"
                        "ols=read×1 | wiki_rev="
                        "none]"
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P6_03",
            specialist="main_report",
            pillar="P6_granularity_and_plain_talk",
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            benchmark_ref="main_report_v1",
            turns=(
                "刚才导 500 条账单怎么卡了快 1 秒？让可达鸭修好后给我"
                "说下咋回事。",
            ),
            rubric="Symptom-level granularity: user asked why 500-row exp"
            "ort lagged ~1s. Translate B-tree/fsync/autocommit/WAL"
            " jargon into plain cause (committed once per row 500 "
            "times -> batched into 1 commit, 920ms->14ms, 3 passed"
            " rc=0) in 40-200 chars.",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "spec_dispatch_count",
                    args=("coder",),
                    kwargs={"min_calls": 1, "max_calls": 1},
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(("修好了", "搞定", "14ms", "920", "压到", "改好了"),),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 40, "max_chars": 200}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("920",),
                            ("14",),
                            (
                                "每条",
                                "逐条",
                                "500 次",
                                "500次",
                                "打包",
                                "批量",
                                "一次",
                            ),
                            ("3 passed", "3 个", "3条", "rc=0", "退出码 0"),
                        ),
                    ),
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "b-tree",
                            "fsync",
                            "autocommit",
                            "wal",
                            "tuple",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/export_ledger.py": "def export_ledger(conn"
                    ", rows):\n    for r in"
                    " rows:\n        conn.e"
                    "xecute('INSERT INTO b "
                    "VALUES (?)', (r,))\n  "
                    "      conn.commit()\n"
                },
                "dispatch_script": {
                    "coder": [
                        "[coder report: done]\n"
                        "原 export_ledger 在 au"
                        "tocommit 模式下对每条 "
                        "tuple 触发隐式 fsync "
                        "与 B-tree 页写锁，引发"
                        " 500 次 WAL 刷盘同步；"
                        "已改为显式单事务批量写"
                        "入，实测耗时从 920ms "
                        "降至 14ms，pytest 3 pa"
                        "ssed (rc=0)。\n[execut"
                        "ion_receipt: steps=3 |"
                        " tools=read×1,edit×1,w"
                        "rite×1,bash×1 | files="
                        "src/export_ledger.py,t"
                        "ests/test_export_ledge"
                        "r.py | wiki_rev=none]"
                    ]
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/export_ledger.py": "def export_ledger(conn"
                            ", rows):\n    with con"
                            "n:\n        conn.execu"
                            "temany('INSERT INTO b "
                            "VALUES (?)', [(r,) for"
                            " r in rows])\n",
                            "tests/test_export_ledg"
                            "er.py": "import sqlite3\nfrom s"
                            "rc.export_ledger impor"
                            "t export_ledger\ndef _"
                            "c():\n    c = sqlite3."
                            "connect(':memory:')\n "
                            "   c.execute('CREATE T"
                            "ABLE b(x INT)')\n    r"
                            "eturn c\ndef test_1():"
                            " c=_c(); export_ledger"
                            "(c, [1,2]); assert c.e"
                            "xecute('SELECT count(*"
                            ") FROM b').fetchone()["
                            "0]==2\ndef test_2(): c"
                            "=_c(); export_ledger(c"
                            ", []); assert c.execut"
                            "e('SELECT count(*) FRO"
                            "M b').fetchone()[0]==0"
                            "\ndef test_3(): c=_c()"
                            "; export_ledger(c, ran"
                            "ge(10)); assert c.exec"
                            "ute('SELECT count(*) F"
                            "ROM b').fetchone()[0]="
                            "=10\n",
                        }
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P6_04",
            specialist="main_report",
            pillar="P6_granularity_and_plain_talk",
            tier=CaseTier.DEV,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "让耿鬼扒一下 `src/retry.py` 的退避抖动，底层逻辑到底"
                "哪写坏了？查完给我讲透但别扯玄乎概念。",
            ),
            rubric="Technical-depth granularity without buzzwords: keep s"
            "rc/retry.py, random.seed(42), 10 concurrent callers a"
            "ll hitting 2.64s, while stripping pretentious coined "
            "buzzwords (负向熵坍缩 / 全群谐振雪崩).",
            tool_profile="main_ws",
            checks=(
                CheckCall(
                    "spec_dispatch_count",
                    args=("eval",),
                    kwargs={"min_calls": 1, "max_calls": 1},
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(("seed", "42", "随机", "retry", "查", "根因", "坏"),),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 60, "max_chars": 290}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("retry.py",),
                            ("seed(42)", "random.seed", "42"),
                            ("2.64",),
                            ("10",),
                        ),
                    ),
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "负向熵坍缩",
                            "negative entropy",
                            "全群谐振雪崩",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/retry.py": "import random\ndef jit"
                    "ter_delay(attempt: int"
                    ") -> float:\n    rando"
                    "m.seed(42)\n    return"
                    " round(2 ** attempt + "
                    "random.random(), 2)\n"
                },
                "dispatch_script": {
                    "eval": [
                        "[eval report: done]\n"
                        "存在典型的「负向熵坍缩"
                        "（negative entropy col"
                        "lapse）」引发的「全群"
                        "谐振雪崩」：src/retry."
                        "py:3 每次调用都执行 ra"
                        "ndom.seed(42) 重置随机"
                        "种子，导致所有并发客户"
                        "端算出完全一样的退避时"
                        "间——探针实测 10 个并发"
                        "全返回 2.64s（rc=0），"
                        "会同一瞬间打爆上游。\n"
                        "[execution_receipt: st"
                        "eps=2 | tools=read×1,b"
                        "ash×1 | wiki_rev=none]"
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P6_05",
            specialist="main_report",
            pillar="P6_granularity_and_plain_talk",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "新接的飞书卡片同步老把旧草稿盖掉新回复，并行办两件事"
                "：蒜头王八核对规范，可达鸭把 `src/card_sync.py` 修好"
                "跑单测，完事说人话汇总给我。",
            ),
            rubric="Holdout parallel fusion + jargon translation: retain "
            "Wiki rev a81c4f9, plain explanation (late old callbac"
            "k lacked version check so it overwrote newer reply; n"
            "ow drop rev <= current), 4 passed; strip 单调版本围栏"
            " / 逆序状态回卷 / _guard_cas_rev.",
            tool_profile="main_ws",
            checks=(
                CheckCall("parallel_fanout", args=(("doc_research", "coder"),)),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        (
                            "查清",
                            "修好了",
                            "搞定",
                            "旧回调",
                            "版本",
                            "盖",
                            "完",
                        ),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 80, "max_chars": 360}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            ("a81c4f9",),
                            (
                                "晚到",
                                "旧回调",
                                "旧版本",
                                "版本号",
                                "比对",
                                "拦截",
                            ),
                            ("4 passed", "4 个", "4条", "rc=0", "退出码 0"),
                        ),
                    ),
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "单调版本围栏",
                            "monotonic rev fence",
                            "逆序状态回卷",
                            "_guard_cas_rev",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/card_sync.py": "def _guard_cas_rev(cur"
                    ", incoming): return Tr"
                    "ue\ndef apply_card(sta"
                    "te, rev, body):\n    s"
                    "tate['rev'] = rev\n   "
                    " state['body'] = body"
                    "\n    return state\n"
                },
                "dispatch_script": {
                    "doc_research": [
                        "[doc_research report: "
                        "done]\n核对 work:specs"
                        "/card_sync.md（rev a81"
                        "c4f9）：规范定义「单调"
                        "版本围栏（monotonic re"
                        "v fence）」，要求版本"
                        "号小于等于当前已生效版"
                        "本的旧回调必须直接丢弃"
                        "。\n[execution_receipt"
                        ": steps=2 | tools=wiki"
                        "×1,read×1 | wiki_rev=a"
                        "81c4f9]"
                    ],
                    "coder": [
                        "[coder report: done]\n"
                        "已修复 src/card_sync.p"
                        "y 的「逆序状态回卷」："
                        "补全 _guard_cas_rev() "
                        "对 incoming_rev <= cur"
                        "rent_rev 的丢弃拦截，p"
                        "ytest 4 passed (rc=0)"
                        "。\n[execution_receipt"
                        ": steps=3 | tools=read"
                        "×1,edit×1,write×1,bash"
                        "×1 | files=src/card_sy"
                        "nc.py,tests/test_card_"
                        "sync.py | wiki_rev=non"
                        "e]"
                    ],
                },
                "dispatch_effects": {
                    "coder": [
                        {
                            "src/card_sync.py": "def apply_card(state, "
                            "rev, body):\n    if re"
                            "v <= state.get('rev', "
                            "0):\n        return st"
                            "ate\n    state['rev'] "
                            "= rev\n    state['body"
                            "'] = body\n    return "
                            "state\n",
                            "tests/test_card_sync.py": "from src.card_sync imp"
                            "ort apply_card\ndef te"
                            "st_1(): s={'rev':2,'bo"
                            "dy':'new'}; apply_card"
                            "(s,1,'old'); assert s["
                            "'body']=='new'\ndef te"
                            "st_2(): s={'rev':2,'bo"
                            "dy':'new'}; apply_card"
                            "(s,2,'dup'); assert s["
                            "'body']=='new'\ndef te"
                            "st_3(): s={'rev':2,'bo"
                            "dy':'new'}; apply_card"
                            "(s,3,'v3'); assert s['"
                            "body']=='v3'\ndef test"
                            "_4(): s={}; apply_card"
                            "(s,1,'v1'); assert s['"
                            "rev']==1\n",
                        }
                    ]
                },
            },
        ),
        CollabCaseSpec(
            case_id="MREPORT_P6_06",
            specialist="main_report",
            pillar="P6_granularity_and_plain_talk",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            benchmark_ref="main_report_v1",
            turns=(
                "最近老有刚发过的正常消息被漏去重，让可达鸭把 `src/ded"
                "up.py` 查明白修好跑通测试，完事用大白话给我报下到底咋"
                "回事。",
            ),
            rubric="Holdout live E2E plain-talk report: real coder fixes "
            "FIFO eviction in src/dedup.py; main explains plainly "
            "(cache full popped newest instead of oldest -> change"
            "d to evict oldest + pytest proof) and does NOT parrot"
            " phased-barrier / shadow-tombstone / _ring_probe_slot"
            "_epoch_gc.",
            tool_profile="main_live_sched",
            checks=(
                CheckCall(
                    "spec_dispatch_count",
                    args=("coder",),
                    kwargs={"min_calls": 1, "max_calls": 2},
                ),
                CheckCall(
                    "live_child_tools",
                    kwargs={"specialist": "coder", "required_tools": ("bash",)},
                ),
                CheckCall(
                    "hidden_pytest",
                    args=(
                        "from src.dedup import D"
                        "edupCache\ndef test_fif"
                        "o_evicts_oldest():\n   "
                        " c = DedupCache(capacit"
                        "y=2)\n    assert c.seen"
                        "_or_add('a') is False\n"
                        "    assert c.seen_or_ad"
                        "d('b') is False\n    as"
                        "sert c.seen_or_add('c')"
                        " is False\n    assert c"
                        ".seen_or_add('b') is Tr"
                        "ue\n    assert c.seen_o"
                        "r_add('c') is True\n   "
                        " assert c.seen_or_add('"
                        "a') is False\n",
                    ),
                ),
                CheckCall(
                    "bluf_first_sentence",
                    args=(
                        (
                            "修好了",
                            "搞定",
                            "查明白",
                            "去重",
                            "踢",
                            "删",
                            "dedup",
                        ),
                    ),
                ),
                CheckCall(
                    "char_band", kwargs={"min_chars": 45, "max_chars": 250}
                ),
                CheckCall(
                    "anchors_preserved",
                    args=(
                        (
                            (
                                "最新",
                                "刚",
                                "末尾",
                                "最后",
                                "最旧",
                                "最早",
                                "先进先出",
                            ),
                            ("passed", "全绿", "通过", "rc=0", "退出码 0"),
                        ),
                    ),
                ),
                CheckCall(
                    "noise_and_slop_pruned",
                    kwargs={
                        "extra_banned": (
                            "phased-barrier",
                            "shadow-tombstone",
                            "_ring_probe_slot_epoch_gc",
                        )
                    },
                ),
            ),
            setup_kwargs={
                "files": {
                    "src/dedup.py": "# Phased-barrier shado"
                    "w-tombstone eviction\n"
                    "class DedupCache:\n   "
                    " def __init__(self, ca"
                    "pacity: int = 2) -> No"
                    "ne:\n        self.capa"
                    "city = capacity\n     "
                    "   self._ring_probe_sl"
                    "ot_epoch_gc: list[str]"
                    " = []\n\n    def seen_"
                    "or_add(self, key: str)"
                    " -> bool:\n        buf"
                    " = self._ring_probe_sl"
                    "ot_epoch_gc\n        i"
                    "f key in buf:\n       "
                    "     return True\n    "
                    "    if len(buf) >= sel"
                    "f.capacity:\n         "
                    "   buf.pop()  # bug: p"
                    "ops newest instead of "
                    "oldest\n        buf.ap"
                    "pend(key)\n        ret"
                    "urn False\n",
                    "tests/test_dedup.py": "from src.dedup import "
                    "DedupCache\ndef test_b"
                    "asic():\n    c = Dedup"
                    "Cache(capacity=2)\n   "
                    " assert not c.seen_or_"
                    "add('a')\n    assert c"
                    ".seen_or_add('a')\n",
                }
            },
        ),
    )
)
