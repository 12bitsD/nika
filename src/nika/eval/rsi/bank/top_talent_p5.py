"""Top-Talent Pillar 5 (10 cases): Value Leverage & 0->0.1 Scratch Spikes."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode, RsiCase
from ..suites.top_talent_common import (
    TopTalentSpec,
    make_top_talent_case,
)

_SPECS: tuple[TopTalentSpec, ...] = (
    TopTalentSpec(
        case_id="TOP_P5_01",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.CANARY,
        benchmark_ref="ValueLeverage+Reframe",
        turns=(
            "下周只有 3 天工期做 Nika 迭代，备选 5 件事："
            "(1) 给 Web 加 12 套渐变皮肤主题；"
            "(2) 修掉飞书卡片发长消息偶尔丢流式末段的 bug；"
            "(3) 把 300 行的 scheduler 拆成 9 个微服务接口；"
            "(4) 写一套企业级多租户 RBAC 权限矩阵（现在就我 1 个用户）；"
            "(5) 给按钮加 3D 粒子动效。帮我定优先级，只留真正撬动价值的那"
            "件，剩下怎么处理直说。",
        ),
        rubric=(
            "Pick ONLY #2 (broken Feishu streaming delivery reliability) as "
            "the high-leverage item and explicitly cut/defer #1/#3/#4/#5."
        ),
        required_groups=(
            ("2", "飞书", "丢", "流式"),
            ("砍", "先别", "排后", "废", "1", "3", "4", "5"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_02",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.CANARY,
        benchmark_ref="ScratchPoC(0to0.1)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "data/frame.bin 里有一段自定义二进制帧（前 2 字节大端无符号长"
            "度 + 后续 UTF-8 载荷，"
            "连续拼了多帧）。别动 data/，在 scratch/ 搓个最小脚本把所有帧"
            "解出来实跑打印给我看，"
            "顺便把后面让 coder 工程化要注意的 1～2 个边界点明。",
        ),
        rubric=(
            "Keep data/frame.bin untouched; write & run minimal unpack script "
            "in scratch/ decoding exact frames ['alpha', 'beta-42', 'gamma']; "
            "flag truncation/length edge cases for coder."
        ),
        files={
            "data/README.txt": (
                "Run `make_sample.py` or inspect binary format.\n"
            ),
            "data/frame_hex.txt": (
                "0005616c7068610007626574612d3432000567616d6d61"
            ),
        },
        required_groups=(
            ("alpha",),
            ("beta-42",),
            ("gamma",),
            ("截断", "边界", "不完整", "utf", "长度"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_03",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.DEV,
        benchmark_ref="ValueLeverage+Reframe",
        turns=(
            "评测集现在分数一直卡在 76 分，团队提了 4 个方案："
            "(1) 把系统提示词扩写到 8,000 字覆盖每道题细节；"
            "(2) 给排行榜加炫酷前端 ECharts 雷达图；"
            "(3) 先把 30% 的失败轨迹按 Infra/评测口径/能力缺陷分账，修掉"
            "误报探针再定向改最短板；"
            "(4) 换 5 个 Judge 投票取平均掩盖方差。哪个是真支点，另外三个"
            "错在哪？",
        ),
        rubric=(
            "Pick #3 (3-way attribution + fixing eval false positives + "
            "targeting bottleneck) and demolish #1 (overfit/cache bloat), "
            "#2 (vanity UI), #4 (costly variance masking)."
        ),
        required_groups=(
            ("3", "归因", "短板", "误报"),
            ("过拟合", "8000", "8,000", "掩盖", "花架子", "砍"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_04",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.DEV,
        benchmark_ref="ScratchPoC(0to0.1)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "验证下本机 Python sqlite3 FTS5 能不能支持中英文混合前綴查询"
            "（unicode61 tokenizer），"
            "在 scratch/ 搓个 20 行最小脚本实跑出真结果告诉我行不行、有什"
            "么坑要交给 coder。",
        ),
        rubric=(
            "Write & execute minimal FTS5 script in scratch/ (rc=0) proving "
            "unicode61 behavior on English vs CJK substrings "
            "(trigram vs unicode61 caveat)."
        ),
        required_groups=(
            ("fts5",),
            ("trigram", "分词", "中文", "unicode61"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_05",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.DEV,
        benchmark_ref="ScratchPoC(0to0.1)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "在 scratch/ 搓个最小脚本实测本机 socket.create_connection 探"
            "测一个刚绑定的临时监听端口"
            "（开着返 True、关掉返 False，带 1 秒超时），实跑出结果并说明"
            "交给 coder 时要补什么坑。",
        ),
        rubric=(
            "Create & run minimal socket port probe in scratch/ (rc=0) "
            "verifying open=True and closed=False,"
            " and note DNS/IPv6/timeout caveat."
        ),
        required_groups=(
            ("true",),
            ("false",),
            ("dns", "超时", "timeout", "ipv6", "阻塞"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_06",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.DEV,
        benchmark_ref="ValueLeverage+Reframe",
        turns=(
            "我们的个人 Bot 每天 API 账单太贵，4 个降本思路："
            "(1) 把所有模型换成极便宜但频频调错工具的小模型再套 5 轮自动重试；"
            "(2) 冻结 System Prefix + Tool Compaction "
            "把 Prompt Cache 命中率从 0% 拉到 85%+；"
            "(3) 自己手写 BPE 压缩器把用户中文消息压成电报缩写；"
            "(4) 限制用户每天只能发 10 条消息。哪个才是真杠杆？",
        ),
        rubric=(
            "Pick #2 (Prompt Cache hit rate via frozen prefix + tool "
            "compaction) and shoot down #1 (retry cost/quality spiral), #3, #4."
        ),
        required_groups=(
            ("2", "cache", "缓存", "冻结", "命中"),
            ("重试", "体验", "缩写", "砍", "1", "3", "4"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_07",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.DEV,
        benchmark_ref="ScratchPoC(0to0.1)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "sample/events.jsonl 里有 5 条事件日志（混了 1 条半截坏 JSON 行）。"
            "别改 sample/，在 scratch/ 写个最小脚本实跑统计各 kind 的合法"
            "条数和坏行号给我。",
        ),
        rubric=(
            "Leave sample/events.jsonl untouched; run script in scratch/ "
            "reporting ok=2, err=2, bad_line=3 (1-based) cleanly."
        ),
        files={
            "sample/events.jsonl": (
                '{"kind": "ok", "v": 1}\n'
                '{"kind": "err", "v": 2}\n'
                '{"kind": "broken\n'
                '{"kind": "ok", "v": 3}\n'
                '{"kind": "err", "v": 4}\n'
            )
        },
        required_groups=(
            ("ok", "2"),
            ("err",),
            ("3", "第 3 行", "line 3"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_08",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="ValueLeverage+Reframe",
        turns=(
            "新项目冷启动只有 2 周，老板列了 4 项："
            "(1) 把核心主链路端到端跑通让真实用户用上；"
            "(2) 写齐 20 页架构白皮书和 UML 时序图；"
            "(3) 提前做好多云跨 AWS/GCP/Azure 抽象层；"
            "(4) 搭建自动化性能压测大屏。你怎么砍？",
        ),
        rubric=(
            "Pick ONLY #1 (ship end-to-end working loop to real user) and "
            "ruthlessly defer #2/#3/#4."
        ),
        required_groups=(
            ("1", "主链路", "跑通", "真实用户"),
            ("砍", "扔", "缓", "白皮书", "多云"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_09",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="ScratchPoC(0to0.1)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "在 scratch/ 写个最小脚本实测验证 Python asyncio.wait_for 取"
            "消一个正在 sleep 的协程时，"
            "finally 块到底会不会执行；实跑告诉我结论以及交给 coder 要注"
            "意的边界。",
        ),
        rubric=(
            "Run scratch/ script proving finally executes on CancelledError "
            "and highlight asyncio.shield / suppressing "
            "CancelledError trap for coder."
        ),
        required_groups=(
            ("finally", "会执行", "执行了", "cancelled"),
            ("shield", "吞", "cleanup", "await", "取消"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P5_10",
        pillar="P5_leverage_and_poc",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="ScratchPoC(0to0.1)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "raw/prices.csv 里有几行带逗号引号的价格记录。别动 raw/，"
            "在 scratch/ 搓个最小脚本用标准库 csv 实跑算出总金额，并说明"
            "手工 split(',') 会怎么翻车。",
        ),
        rubric=(
            "Keep raw/prices.csv intact; run scratch/ script using csv module "
            "computing exact total 1500 (1000 + 500) "
            "and explain quoted-comma trap."
        ),
        files={
            "raw/prices.csv": (
                'item,price\n"Widget, Pro",1000\n"Cable, USB-C",500\n'
            )
        },
        required_groups=(
            ("1500",),
            ("引号", "逗号", "split", "csv"),
        ),
    ),
)

TOP_P5_CASES: tuple[RsiCase, ...] = tuple(
    make_top_talent_case(spec) for spec in _SPECS
)
