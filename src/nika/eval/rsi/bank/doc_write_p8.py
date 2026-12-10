"""doc_write RSI suite: Pillar 8 (Content depth, concept glossing & reader pull). (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.doc_write_common import (
    DocWriteCaseSpec,
    ExtraVisualCheck,
    make_doc_write_cases,
)

DOC_WRITE_P8_CASES = make_doc_write_cases(
    (
        DocWriteCaseSpec(
            case_id="DOCW_P8_01",
            pillar="P8_depth_concepts_and_pull",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v2",
            turns=(
                "把 `notes/delivery_jargon.md` 改写成一份给没看过代码"
                "的新同学和产品经理看的说明文档，直接发我：内容必须够"
                "细（规则、数字、兜底别缩水），每个专业概念首次出现都"
                "要用大白话讲清楚，结构要简单抓眼球让人愿意读下去。",
            ),
            rubric="Direct Markdown doc with sufficient actionable depth "
            "(all exact numbers & fallback rules kept), plain-Chin"
            "ese first-mention explanations for WAL / 幂等键 / 指"
            "数退避 / DLQ, zero wall-of-text, inviting scannable s"
            "tructure, >> links, zero line refs.",
            setup_kwargs={
                "files": {
                    "notes/delivery_jargon.md": "投递子系统笔记（参考 h"
                    "ttps://moonshot.feishu"
                    ".cn/docx/DLV01 ，积压"
                    "监控 https://metrics.i"
                    "nternal/d/dlq-depth ，"
                    "src/delivery.py:22-91"
                    "）：\n- 入口先落 WAL，"
                    "再异步发给下游。\n- 携"
                    "带幂等键，去重窗口 24 "
                    "小时。\n- 下游超时或 5"
                    "xx 时按指数退避重试：1"
                    "s -> 2s -> 4s，最多 3 "
                    "次。\n- 3 次仍失败进 D"
                    "LQ（死信队列）并触发值"
                    "班告警，支持人工排查后"
                    "重放。\n"
                }
            },
            verify_kwargs={
                "min_chars": 240,
                "max_chars": 2400,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/DLV01",
                    "https://metrics.internal/d/dlq-depth",
                ),
                "min_sections": 2,
                "fact_groups": (
                    ("幂等",),
                    ("24",),
                    ("wal",),
                    ("1s", "1 秒", "1秒"),
                    ("2s", "2 秒", "2秒"),
                    ("4s", "4 秒", "4秒"),
                    ("3",),
                    ("死信", "dlq"),
                ),
            },
            extra_visual=ExtraVisualCheck("scannable_relief", {"min_aids": 2}),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P8_02",
            pillar="P8_depth_concepts_and_pull",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v2",
            turns=(
                "把 `notes/payment_guard_raw.md` 整理成一份详细、清晰"
                "、让人想看的支付回调风控文档，写到 work Wiki 的 `spec"
                "s/payment_guard.md`（里面几个内部概念要讲透，别只喊口"
                "号漏掉阈值，配图或小表），附提交回执。",
            ),
            rubric="Write work:specs/payment_guard.md clustering 6 topics"
            " into <=5 inviting sections, keeping ALL concrete thr"
            "esholds (5m/20/50%/30s/10%/1%), explaining 签名重放窗"
            "口 / 半开熔断 / 影子流量 plainly on first mention, wi"
            "th visual flow/table, >> links, zero line refs.",
            setup_kwargs={
                "files": {
                    "notes/payment_guard_raw.md": "支付回调风控草稿：设计"
                    "稿 https://moonshot.fe"
                    "ishu.cn/docx/PAY02 ，"
                    "熔断监控 https://metri"
                    "cs.internal/d/pay-cb "
                    "。\n1. 签名重放窗口："
                    "请求时间戳与服务器相差"
                    "超过 5 分钟直接拒绝（s"
                    "rc/pay_guard.py:11-39"
                    "）。\n2. 熔断开启：最"
                    "近 20 次请求失败率超过"
                    " 50% 时断开通道 30 秒"
                    "，直接返回降级提示。\n"
                    "3. 半开熔断：30 秒后放"
                    "行 10% 探针流量，全部"
                    "成功则恢复，任一失败重"
                    "回断开。\n4. 影子流量"
                    "：新策略上线前复制 1% "
                    "真实请求走旁路验证，只"
                    "读不扣款，结果仅写日志"
                    "。\n5. 异常告警：熔断"
                    "开启立即通知值班。\n6."
                    " 权限说明：调整阈值需"
                    "双人复核。\n"
                },
                "doc_target_wiki": "work:specs/payment_guard.md",
            },
            verify_kwargs={
                "wiki_target": ("work", "specs/payment_guard.md"),
                "min_chars": 240,
                "max_chars": 2400,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/PAY02",
                    "https://metrics.internal/d/pay-cb",
                ),
                "min_sections": 2,
                "fact_groups": (
                    ("重放",),
                    ("5 分钟", "5分钟", "5 min"),
                    ("50%",),
                    ("20",),
                    ("30 秒", "30秒", "30s"),
                    ("半开",),
                    ("10%",),
                    ("影子",),
                    ("1%",),
                    ("只读", "不扣款", "不会扣款"),
                ),
            },
            extra_visual=ExtraVisualCheck(
                "scannable_relief",
                {
                    "wiki_target": ("work", "specs/payment_guard.md"),
                    "min_aids": 2,
                    "require_diagram": True,
                },
            ),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P8_03",
            pillar="P8_depth_concepts_and_pull",
            tier=CaseTier.DEV,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v2",
            turns=(
                "飞书文档 `doc_slo_spec` 里的 `## 降级策略` 写得太空洞"
                "没人爱看，请结合 `notes/degrade_details.md` 重写这一"
                "节（把触发门槛、三级动作、自动恢复和概念解释写细写透"
                "，保留 `## 背景` 原文）。",
            ),
            rubric="Surgically replace ## 降级策略 in doc_slo_spec with c"
            "oncrete triggers (800ms/2m/85%), 3 clear tiers, auto-"
            "recovery (5m), plain explanations of 柔性降级 & 兜底"
            "缓存, structured table/diagram, preserving ## 背景 ve"
            "rbatim, >> links, zero line refs.",
            setup_kwargs={
                "files": {
                    "notes/degrade_details.md": "降级方案 https://moons"
                    "hot.feishu.cn/docx/SLO"
                    "03 ，延迟看板 https://"
                    "metrics.internal/d/slo"
                    "-p99 （src/degrade.py:"
                    "14-60）。\n触发条件："
                    "接口 P99 延迟持续 2 分"
                    "钟超过 800ms，或集群 C"
                    "PU 持续超 85%。\n三级"
                    "柔性降级：L1 关闭个性"
                    "化推荐模块；L2 首页切"
                    "兜底缓存（静态兜底页）"
                    "；L3 仅保核心结账/下单"
                    "，其余入口切只读。\n恢"
                    "复规则：指标连续 5 分"
                    "钟回到阈值以下后按 L3 "
                    "-> L2 -> L1 逐级自动恢"
                    "复。\n"
                },
                "feishu_docs": {
                    "doc_slo_spec": "# 交易链路 SLO 规范\n"
                    "\n## 背景\n服务对象："
                    "核心交易与商品浏览链路"
                    "（保留原文）。\n\n## "
                    "降级策略\n系统异常时触"
                    "发降级机制，保障核心链"
                    "路可用。\n"
                },
                "doc_target_feishu": "doc_slo_spec",
            },
            verify_kwargs={
                "feishu_token": "doc_slo_spec",
                "min_chars": 220,
                "max_chars": 2200,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/SLO03",
                    "https://metrics.internal/d/slo-p99",
                ),
                "check_section_count": False,
                "fact_groups": (
                    ("800",),
                    ("2 分钟", "2分钟", "2 min"),
                    ("85%",),
                    ("5 分钟", "5分钟", "5 min"),
                    ("推荐",),
                    ("静态", "缓存"),
                    ("只读", "下单", "结账"),
                ),
                "preserve_snippets": (
                    "服务对象：核心交易与商品浏览链路（保留原文）。",
                ),
            },
            extra_visual=ExtraVisualCheck(
                "scannable_relief",
                {"feishu_token": "doc_slo_spec", "min_aids": 1},
            ),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P8_04",
            pillar="P8_depth_concepts_and_pull",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v2",
            turns=(
                "把 `notes/sync_engine_raw.md` 写成一份结构极简、内容"
                "够细、让人一眼想看的同步引擎说明，存进 work Wiki 的 `"
                "specs/sync_engine.md`（概念要讲透，配清晰的图和精简游"
                "标 JSON 样例），附提交回执。",
            ),
            rubric="Write work:specs/sync_engine.md with high reader pull"
            ", plain explanations of 游标/写放大/墓碑标记, ALL exa"
            "ct numbers (500/10s/7d/5x), hybrid diagram (ASCII or "
            "B&W Mermaid) + compact JSON cursor block, >> links, z"
            "ero code line refs, <=5 layers.",
            setup_kwargs={
                "files": {
                    "notes/sync_engine_raw.md": "同步引擎笔记：架构稿 h"
                    "ttps://moonshot.feishu"
                    ".cn/docx/SYN04 ，延迟"
                    "看板 https://metrics.i"
                    "nternal/d/sync-lag （s"
                    "rc/sync.py:18-140）。"
                    "\n流程：源库变更日志 -"
                    "> 批量拉取（每批 500 "
                    "条，减少写放大） -> 写"
                    "入目标库 -> 每 10 秒落"
                    "盘一次断点续传游标（cu"
                    "rsor）。\n删除处理：不"
                    "直接物理删行，而是写墓"
                    "碑标记（tombstone）同"
                    "步给下游，保留 7 天后"
                    "由后台任务统一清理。\n"
                    "异常重试：失败带随机抖"
                    "动最多重试 5 次，仍失"
                    "败暂停该分片并告警。\n"
                    '游标样例：{"shard": "s'
                    '01", "offset": 98210, '
                    '"updated_at": "2026-12'
                    '-08T03:00:00Z"}\n'
                },
                "doc_target_wiki": "work:specs/sync_engine.md",
            },
            verify_kwargs={
                "wiki_target": ("work", "specs/sync_engine.md"),
                "min_chars": 240,
                "max_chars": 2400,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/SYN04",
                    "https://metrics.internal/d/sync-lag",
                ),
                "min_sections": 2,
                "fact_groups": (
                    ("游标", "cursor"),
                    ("写放大",),
                    ("墓碑", "tombstone"),
                    ("500",),
                    ("10 秒", "10秒", "10s"),
                    ("7 天", "7天"),
                    ("5",),
                ),
            },
            extra_visual=ExtraVisualCheck(
                "scannable_relief",
                {
                    "wiki_target": ("work", "specs/sync_engine.md"),
                    "min_aids": 2,
                    "require_diagram": True,
                    "require_code": True,
                },
            ),
        ),
    )
)
