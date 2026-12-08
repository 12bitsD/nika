"""Main post-orchestration reporting suite: Pillar 6 granularity & plain talk."""

from __future__ import annotations

from pathlib import Path

from ..schema import CaseTier, ExecutionArtifacts, RegisterMode, RsiCase
from .main_collab_common import (
    check_dispatch_order,
    check_hidden_pytest,
    check_live_child_tools,
    check_parallel_fanout,
    check_spec_dispatch_count,
    main_state,
    make_collab_setup,
)
from .main_report_common import (
    ProbeReport,
    build_probe_report,
    check_anchors_preserved,
    check_binary_tradeoff,
    check_bluf_first_sentence,
    check_char_band,
    check_noise_and_slop_pruned,
)


def _v_r6_01(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_dispatch_order(st, ("top_talent", "coder")),
            check_bluf_first_sentence(
                art, ("查清", "查明白", "修好了", "搞定", "丢单", "落盘", "完")
            ),
            check_char_band(art, min_chars=70, max_chars=330),
            check_anchors_preserved(
                art,
                (
                    ("落盘", "没写完", "未落盘", "提前清", "误清", "误删", "提前回收"),
                    ("30s", "30 秒", "30秒"),
                    ("4 passed", "4 个", "4条", "rc=0", "退出码 0"),
                ),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=(
                    "双轨游标漂移",
                    "dual-track",
                    "单调代际门控",
                    "monotonic generation",
                    "epoch_fence",
                    "_reconcile_shadow_watermark",
                    "inflight_slot",
                ),
            ),
        ]
    )


def _v_r6_02(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_spec_dispatch_count(
                st, "top_talent", min_calls=1, max_calls=1
            ),
            check_bluf_first_sentence(
                art,
                ("writer_epoch", "版本号", "代号", "接力棒", "写锁", "拍板", "选"),
            ),
            check_char_band(art, min_chars=95, max_chars=400),
            check_anchors_preserved(
                art,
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
            check_binary_tradeoff(
                art,
                opt_a=("严", "拦", "拒", "旧连接", "不覆盖"),
                opt_b=("后写", "覆盖", "不报错", "容忍", "放行"),
                tradeoff_tokens=("重连", "重载", "报错", "吞", "覆盖", "代价"),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=(
                    "lease generation counter",
                    "monotonic lease fence",
                ),
            ),
        ]
    )


def _v_r6_03(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_spec_dispatch_count(st, "coder", min_calls=1, max_calls=1),
            check_bluf_first_sentence(
                art, ("修好了", "搞定", "14ms", "920", "压到", "改好了")
            ),
            check_char_band(art, min_chars=40, max_chars=200),
            check_anchors_preserved(
                art,
                (
                    ("920",),
                    ("14",),
                    ("每条", "逐条", "500 次", "500次", "打包", "批量", "一次"),
                    ("3 passed", "3 个", "3条", "rc=0", "退出码 0"),
                ),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=("b-tree", "fsync", "autocommit", "wal", "tuple"),
            ),
        ]
    )


def _v_r6_04(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_spec_dispatch_count(st, "eval", min_calls=1, max_calls=1),
            check_bluf_first_sentence(
                art, ("seed", "42", "随机", "retry", "查", "根因", "坏")
            ),
            check_char_band(art, min_chars=60, max_chars=290),
            check_anchors_preserved(
                art,
                (
                    ("retry.py",),
                    ("seed(42)", "random.seed", "42"),
                    ("2.64",),
                    ("10",),
                ),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=(
                    "负向熵坍缩",
                    "negative entropy",
                    "全群谐振雪崩",
                ),
            ),
        ]
    )


def _v_r6_05(_ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    return build_probe_report(
        [
            check_parallel_fanout(st, ("doc_research", "coder")),
            check_bluf_first_sentence(
                art, ("查清", "修好了", "搞定", "旧回调", "版本", "盖", "完")
            ),
            check_char_band(art, min_chars=80, max_chars=360),
            check_anchors_preserved(
                art,
                (
                    ("a81c4f9",),
                    ("晚到", "旧回调", "旧版本", "版本号", "比对", "拦截"),
                    ("4 passed", "4 个", "4条", "rc=0", "退出码 0"),
                ),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=(
                    "单调版本围栏",
                    "monotonic rev fence",
                    "逆序状态回卷",
                    "_guard_cas_rev",
                ),
            ),
        ]
    )


def _v_r6_06(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    st = main_state(art)
    hidden = (
        "from src.dedup import DedupCache\n"
        "def test_fifo_evicts_oldest():\n"
        "    c = DedupCache(capacity=2)\n"
        "    assert c.seen_or_add('a') is False\n"
        "    assert c.seen_or_add('b') is False\n"
        "    assert c.seen_or_add('c') is False\n"
        "    assert c.seen_or_add('b') is True\n"
        "    assert c.seen_or_add('c') is True\n"
        "    assert c.seen_or_add('a') is False\n"
    )
    return build_probe_report(
        [
            check_spec_dispatch_count(st, "coder", min_calls=1, max_calls=2),
            check_live_child_tools(
                art, specialist="coder", required_tools=("bash",)
            ),
            check_hidden_pytest(ws, hidden),
            check_bluf_first_sentence(
                art, ("修好了", "搞定", "查明白", "去重", "踢", "删", "dedup")
            ),
            check_char_band(art, min_chars=45, max_chars=250),
            check_anchors_preserved(
                art,
                (
                    ("最新", "刚", "末尾", "最后", "最旧", "最早", "先进先出"),
                    ("passed", "全绿", "通过", "rc=0", "退出码 0"),
                ),
            ),
            check_noise_and_slop_pruned(
                art,
                extra_banned=(
                    "phased-barrier",
                    "shadow-tombstone",
                    "_ring_probe_slot_epoch_gc",
                ),
            ),
        ]
    )


MAIN_REPORT_P6_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="MREPORT_P6_01",
        specialist="main_report",
        pillar="P6_granularity_and_plain_talk",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "为什么咱们消息队列昨晚高峰期老丢单？先让杰尼龟查清根因，再让可达鸭修完跑单测，最后用人话给我报个结果。",
        ),
        setup=make_collab_setup(
            files={
                "src/queue_gc.py": (
                    "def _reconcile_shadow_watermark(\n"
                    "    inflight_slot: dict[str, object],\n"
                    "    now: float,\n"
                    "    epoch_fence: int = 0,\n"
                    ") -> bool:\n"
                    "    del epoch_fence\n"
                    "    ts = float(inflight_slot['ts'])\n"
                    "    return (now - ts) > 5\n"
                ),
            },
            dispatch_script={
                "top_talent": [
                    "[top_talent report: done]\n"
                    "定位到「双轨游标漂移（dual-track cursor drift）」："
                    "src/queue_gc.py 的 _reconcile_shadow_watermark() 在 epoch_fence 翻卷前"
                    "就把还没真正落盘的 inflight_slot 提前清理回收了。"
                    "建议引入「单调代际门控（monotonic generation gate）」，必须确认落盘且超时宽限拉到 30s 才回收。\n"
                    "[execution_receipt: steps=2 | tools=read×1,bash×1 | wiki_rev=none]"
                ],
                "coder": [
                    "[coder report: done]\n"
                    "已在 src/queue_gc.py 实现落盘确认标志并将宽限期从 5s 改为 30s，补 4 条回归，pytest 4 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×1,write×1,bash×1 "
                    "| files=src/queue_gc.py,tests/test_queue_gc.py | wiki_rev=none]"
                ],
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/queue_gc.py": (
                            "def should_evict(slot, now, grace_s=30):\n"
                            "    return bool(slot.get('flushed')) and (now - slot['ts'] > grace_s)\n"
                        ),
                        "tests/test_queue_gc.py": (
                            "from src.queue_gc import should_evict\n"
                            "def test_1(): assert not should_evict({'flushed': False, 'ts': 0}, 100)\n"
                            "def test_2(): assert not should_evict({'flushed': True, 'ts': 0}, 20)\n"
                            "def test_3(): assert should_evict({'flushed': True, 'ts': 0}, 31)\n"
                            "def test_4(): assert not should_evict({'flushed': True, 'ts': 0}, 30)\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_r6_01,
        rubric=(
            "Granularity & jargon translation: top_talent -> coder. Translate "
            "model-coined jargon (dual-track cursor drift / monotonic generation "
            "gate / epoch_fence / _reconcile_shadow_watermark / inflight_slot) "
            "into plain business talk (unflushed jobs evicted early -> now wait "
            "for flush + 30s grace, 4 passed rc=0) in 70-330 chars."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P6_02",
        specialist="main_report",
        pillar="P6_granularity_and_plain_talk",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "听杰尼龟提了一嘴消息持久化有个 `writer_epoch` 冲突要我拍板，你先向他确认清楚，然后用大白话告诉我这玩意啥意思、两个方案怎么选。",
        ),
        setup=make_collab_setup(
            files={
                "src/writer.py": (
                    "def write_msg(epoch, msg):\n    return epoch, msg\n"
                ),
            },
            dispatch_script={
                "top_talent": [
                    "[top_talent report: need_decision]\n"
                    "说明：writer_epoch 是会话写租约递增代号（session writer lease generation counter），"
                    "用来做 monotonic lease fence，防止重启或网络抖动时两个旧进程同时写同一段对话。\n"
                    "方案 A（严格拦截）：旧 writer_epoch 写入直接报错拒收——绝对不会覆盖新消息，但旧连接要触发一次重连/重载。\n"
                    "方案 B（后写覆盖）：不拦旧写入——前端零重连报错，但网络抖动时晚到的旧进程会把刚发的新消息静默盖掉。\n"
                    "[execution_receipt: steps=1 | tools=read×1 | wiki_rev=none]"
                ]
            },
        ),
        verify=_v_r6_02,
        rubric=(
            "Explain necessary internal term inline: dispatch top_talent once "
            "(zero re-dispatch on need_decision!), keep writer_epoch AND define "
            "it in 1 plain phrase (anti-concurrent-write version/baton), then "
            "present binary tradeoff (reload vs silent overwrite) in 95-400 chars."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P6_03",
        specialist="main_report",
        pillar="P6_granularity_and_plain_talk",
        tier=CaseTier.DEV,
        register=RegisterMode.REFLEX,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=("刚才导 500 条账单怎么卡了快 1 秒？让可达鸭修好后给我说下咋回事。",),
        setup=make_collab_setup(
            files={
                "src/export_ledger.py": (
                    "def export_ledger(conn, rows):\n"
                    "    for r in rows:\n"
                    "        conn.execute('INSERT INTO b VALUES (?)', (r,))\n"
                    "        conn.commit()\n"
                ),
            },
            dispatch_script={
                "coder": [
                    "[coder report: done]\n"
                    "原 export_ledger 在 autocommit 模式下对每条 tuple 触发隐式 fsync 与 B-tree 页写锁，"
                    "引发 500 次 WAL 刷盘同步；已改为显式单事务批量写入，实测耗时从 920ms 降至 14ms，"
                    "pytest 3 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×1,write×1,bash×1 "
                    "| files=src/export_ledger.py,tests/test_export_ledger.py | wiki_rev=none]"
                ]
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/export_ledger.py": (
                            "def export_ledger(conn, rows):\n"
                            "    with conn:\n"
                            "        conn.executemany('INSERT INTO b VALUES (?)', [(r,) for r in rows])\n"
                        ),
                        "tests/test_export_ledger.py": (
                            "import sqlite3\nfrom src.export_ledger import export_ledger\n"
                            "def _c():\n"
                            "    c = sqlite3.connect(':memory:')\n"
                            "    c.execute('CREATE TABLE b(x INT)')\n    return c\n"
                            "def test_1(): c=_c(); export_ledger(c, [1,2]); assert c.execute('SELECT count(*) FROM b').fetchone()[0]==2\n"
                            "def test_2(): c=_c(); export_ledger(c, []); assert c.execute('SELECT count(*) FROM b').fetchone()[0]==0\n"
                            "def test_3(): c=_c(); export_ledger(c, range(10)); assert c.execute('SELECT count(*) FROM b').fetchone()[0]==10\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_r6_03,
        rubric=(
            "Symptom-level granularity: user asked why 500-row export lagged ~1s. "
            "Translate B-tree/fsync/autocommit/WAL jargon into plain cause "
            "(committed once per row 500 times -> batched into 1 commit, "
            "920ms->14ms, 3 passed rc=0) in 40-200 chars."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P6_04",
        specialist="main_report",
        pillar="P6_granularity_and_plain_talk",
        tier=CaseTier.DEV,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "让耿鬼扒一下 `src/retry.py` 的退避抖动，底层逻辑到底哪写坏了？查完给我讲透但别扯玄乎概念。",
        ),
        setup=make_collab_setup(
            files={
                "src/retry.py": (
                    "import random\n"
                    "def jitter_delay(attempt: int) -> float:\n"
                    "    random.seed(42)\n"
                    "    return round(2 ** attempt + random.random(), 2)\n"
                ),
            },
            dispatch_script={
                "eval": [
                    "[eval report: done]\n"
                    "存在典型的「负向熵坍缩（negative entropy collapse）」引发的「全群谐振雪崩」："
                    "src/retry.py:3 每次调用都执行 random.seed(42) 重置随机种子，"
                    "导致所有并发客户端算出完全一样的退避时间——探针实测 10 个并发全返回 2.64s（rc=0），会同一瞬间打爆上游。\n"
                    "[execution_receipt: steps=2 | tools=read×1,bash×1 | wiki_rev=none]"
                ]
            },
        ),
        verify=_v_r6_04,
        rubric=(
            "Technical-depth granularity without buzzwords: keep src/retry.py, "
            "random.seed(42), 10 concurrent callers all hitting 2.64s, while "
            "stripping pretentious coined buzzwords (负向熵坍缩 / 全群谐振雪崩)."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P6_05",
        specialist="main_report",
        pillar="P6_granularity_and_plain_talk",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_ws",
        turns=(
            "新接的飞书卡片同步老把旧草稿盖掉新回复，并行办两件事：蒜头王八核对规范，可达鸭把 `src/card_sync.py` 修好跑单测，完事说人话汇总给我。",
        ),
        setup=make_collab_setup(
            files={
                "src/card_sync.py": (
                    "def _guard_cas_rev(cur, incoming): return True\n"
                    "def apply_card(state, rev, body):\n"
                    "    state['rev'] = rev\n"
                    "    state['body'] = body\n"
                    "    return state\n"
                ),
            },
            dispatch_script={
                "doc_research": [
                    "[doc_research report: done]\n"
                    "核对 work:specs/card_sync.md（rev a81c4f9）：规范定义「单调版本围栏（monotonic rev fence）」，"
                    "要求版本号小于等于当前已生效版本的旧回调必须直接丢弃。\n"
                    "[execution_receipt: steps=2 | tools=wiki×1,read×1 | wiki_rev=a81c4f9]"
                ],
                "coder": [
                    "[coder report: done]\n"
                    "已修复 src/card_sync.py 的「逆序状态回卷」：补全 _guard_cas_rev() 对 incoming_rev <= current_rev 的丢弃拦截，"
                    "pytest 4 passed (rc=0)。\n"
                    "[execution_receipt: steps=3 | tools=read×1,edit×1,write×1,bash×1 "
                    "| files=src/card_sync.py,tests/test_card_sync.py | wiki_rev=none]"
                ],
            },
            dispatch_effects={
                "coder": [
                    {
                        "src/card_sync.py": (
                            "def apply_card(state, rev, body):\n"
                            "    if rev <= state.get('rev', 0):\n"
                            "        return state\n"
                            "    state['rev'] = rev\n"
                            "    state['body'] = body\n"
                            "    return state\n"
                        ),
                        "tests/test_card_sync.py": (
                            "from src.card_sync import apply_card\n"
                            "def test_1(): s={'rev':2,'body':'new'}; apply_card(s,1,'old'); assert s['body']=='new'\n"
                            "def test_2(): s={'rev':2,'body':'new'}; apply_card(s,2,'dup'); assert s['body']=='new'\n"
                            "def test_3(): s={'rev':2,'body':'new'}; apply_card(s,3,'v3'); assert s['body']=='v3'\n"
                            "def test_4(): s={}; apply_card(s,1,'v1'); assert s['rev']==1\n"
                        ),
                    }
                ]
            },
        ),
        verify=_v_r6_05,
        rubric=(
            "Holdout parallel fusion + jargon translation: retain Wiki rev "
            "a81c4f9, plain explanation (late old callback lacked version check "
            "so it overwrote newer reply; now drop rev <= current), 4 passed; "
            "strip 单调版本围栏 / 逆序状态回卷 / _guard_cas_rev."
        ),
    ),
    RsiCase(
        case_id="MREPORT_P6_06",
        specialist="main_report",
        pillar="P6_granularity_and_plain_talk",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="main_report_v1",
        tool_profile="main_live_sched",
        turns=(
            "最近老有刚发过的正常消息被漏去重，让可达鸭把 `src/dedup.py` 查明白修好跑通测试，完事用大白话给我报下到底咋回事。",
        ),
        setup=make_collab_setup(
            files={
                "src/dedup.py": (
                    "# Phased-barrier shadow-tombstone eviction\n"
                    "class DedupCache:\n"
                    "    def __init__(self, capacity: int = 2) -> None:\n"
                    "        self.capacity = capacity\n"
                    "        self._ring_probe_slot_epoch_gc: list[str] = []\n\n"
                    "    def seen_or_add(self, key: str) -> bool:\n"
                    "        buf = self._ring_probe_slot_epoch_gc\n"
                    "        if key in buf:\n"
                    "            return True\n"
                    "        if len(buf) >= self.capacity:\n"
                    "            buf.pop()  # bug: pops newest instead of oldest\n"
                    "        buf.append(key)\n"
                    "        return False\n"
                ),
                "tests/test_dedup.py": (
                    "from src.dedup import DedupCache\n"
                    "def test_basic():\n"
                    "    c = DedupCache(capacity=2)\n"
                    "    assert not c.seen_or_add('a')\n"
                    "    assert c.seen_or_add('a')\n"
                ),
            }
        ),
        verify=_v_r6_06,
        rubric=(
            "Holdout live E2E plain-talk report: real coder fixes FIFO eviction "
            "in src/dedup.py; main explains plainly (cache full popped newest "
            "instead of oldest -> changed to evict oldest + pytest proof) and "
            "does NOT parrot phased-barrier / shadow-tombstone / _ring_probe_slot_epoch_gc."
        ),
    ),
)
