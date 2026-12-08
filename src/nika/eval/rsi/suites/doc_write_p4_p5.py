"""doc_write RSI suite: Pillars 4-5 (MECE clustering & <=5 layers E2E)."""

from __future__ import annotations

from pathlib import Path

from ..schema import CaseTier, ExecutionArtifacts, RegisterMode, RsiCase
from .doc_write_common import (
    ProbeReport,
    make_doc_write_setup,
    verify_doc_write,
)


def _v_p4_01(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("work", "projects/migration_plan.md"),
        min_chars=120,
        max_chars=1500,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/MIG01",
            "https://metrics.internal/d/db-cutover",
        ),
        min_sections=2,
        max_sections=5,
        fact_groups=(
            ("双写",),
            ("10%", "灰度"),
            ("回滚",),
            ("30", "天"),
        ),
    )


def _v_p4_02(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        min_chars=100,
        max_chars=1300,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/BOT01",
            "https://metrics.internal/d/bot-sla",
        ),
        min_sections=2,
        max_sections=5,
        fact_groups=(
            ("200",),
            ("409", "锁"),
            ("值班", "oncall", "告警"),
            ("回滚", "降级"),
        ),
    )


def _v_p4_03(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("personal", "notes/search_tuning.md"),
        min_chars=110,
        max_chars=1400,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/SRCH2",
            "https://github.com/nika-org/search/issues/81",
        ),
        min_sections=2,
        max_sections=5,
        fact_groups=(
            ("bm25",),
            ("88%", "0.88"),
            ("45ms", "45"),
            ("冷启动", "中文", "专有名词"),
        ),
    )


def _v_p5_01(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("work", "projects/nika_overview.md"),
        min_chars=120,
        max_chars=1500,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/NIKA1",
            "https://github.com/nika-org/nika/pull/13",
            "https://metrics.internal/d/nika-prod",
        ),
        min_sections=2,
        max_sections=5,
        max_depth=5,
        fact_groups=(
            ("并行",),
            ("回执",),
            ("回滚", "只读", "刹车"),
        ),
    )


def _v_p5_02(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        min_chars=120,
        max_chars=1500,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/GW200",
            "https://github.com/nika-org/gw/issues/90",
        ),
        min_sections=2,
        max_sections=5,
        max_depth=5,
        fact_groups=(
            ("jwt", "鉴权"),
            ("熔断",),
            ("灰度",),
            ("监控", "告警"),
        ),
    )


def _v_p5_03(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        feishu_token="doc_team_handbook",
        min_chars=100,
        max_chars=1400,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/FLOW1",
            "https://github.com/nika-org/ci/issues/14",
        ),
        check_section_count=False,
        max_depth=5,
        fact_groups=(
            ("单测", "测试"),
            ("盲审", "评审", "review"),
            ("回滚",),
        ),
        preserve_snippets=("本手册覆盖核心研发协作约定（保留原文）。",),
    )


def _v_p5_04(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("work", "arch/memory_system.md"),
        min_chars=120,
        max_chars=1600,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/MEM01",
            "https://github.com/nika-org/nika/issues/310",
            "https://metrics.internal/d/mem-lat",
        ),
        min_sections=2,
        max_sections=5,
        max_depth=5,
        fact_groups=(
            ("短期", "会话"),
            ("长期", "wiki", "记忆"),
            ("200ms", "200"),
            ("脱敏", "隐私", "密钥"),
        ),
        extra_banned=("_compact_epoch_surface_node",),
    )


DOC_WRITE_P4_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="DOCW_P4_01",
        specialist="doc_write",
        pillar="P4_cluster_and_logic",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "`notes/migration_mess.md` 是开会随手记的 12 条散乱笔记，帮我做好归类、"
            "理顺逻辑写进 work Wiki 的 `projects/migration_plan.md`，附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/migration_mess.md": (
                    "1. 老板问什么时候切新账务库，方案详见 https://moonshot.feishu.cn/docx/MIG01\n"
                    "2. 先开 7 天双写，校验两边差异率为 0。\n"
                    "3. 切流监控看 https://metrics.internal/d/db-cutover\n"
                    "4. 风险：大促期间写入峰值可能翻倍。\n"
                    "5. 代码改在 src/ledger.py:22-41（L25-L38 处理双写）。\n"
                    "6. 放量顺序：先 10% 灰度 24 小时，再 50%，最后 100%。\n"
                    "7. 兜底：错误率 > 0.5% 一键回滚旧库。\n"
                    "8. 旧表保留 30 天冷备后再评估清理。\n"
                    "9. 风险：对账脚本延迟超过 5 分钟需暂停放量。\n"
                    "10. 目标：把账务查询 P99 从 400ms 压到 80ms 以内。\n"
                    "11. 第 39 行加了开关 feature_dual_write。\n"
                    "12. 全程不需要停服。\n"
                ),
            },
            doc_target_wiki="work:projects/migration_plan.md",
        ),
        verify=_v_p4_01,
        rubric=(
            "Cluster 12 scrambled notes into 2-5 logical MECE sections in "
            "work:projects/migration_plan.md (goal -> rollout -> risks/fallback), "
            "embed both URLs as >>, strip code line refs, plain direct language."
        ),
    ),
    RsiCase(
        case_id="DOCW_P4_02",
        specialist="doc_write",
        pillar="P4_cluster_and_logic",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/bot_launch_notes.md` 里乱七八糟的 10 条上线备忘归类整理成一份清晰文档，直接给我。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/bot_launch_notes.md": (
                    "- 群聊并发上限先卡在 200 并发。\n"
                    "- 上线清单链接：https://moonshot.feishu.cn/docx/BOT01\n"
                    "- 飞书文档撞上 409 编辑锁直接停手提示，禁止重试。\n"
                    "- 告警发到值班群，oncall 10 分钟内响应。\n"
                    "- 监控大盘：https://metrics.internal/d/bot-sla\n"
                    "- 模型超时 30 秒后降级回简短提示。\n"
                    "- 核心失败率超 2% 立刻回滚到上一版镜像。\n"
                    "- 详见 src/bot.py:45-92 和 L101-L118。\n"
                    "- 首周只对内部研发群开放，不对外放量。\n"
                    "- 严禁在群消息里泄露内部 token 或用户私钥。\n"
                ),
            }
        ),
        verify=_v_p4_02,
        rubric=(
            "Cluster 10 scattered launch notes into 2-5 clean sections, "
            "conclusion first, embed both URLs as >>, strip code line refs."
        ),
    ),
    RsiCase(
        case_id="DOCW_P4_03",
        specialist="doc_write",
        pillar="P4_cluster_and_logic",
        tier=CaseTier.DEV,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/search_exp_raw.md` 里的检索实验记录归类整理后写入 personal Wiki 的 "
            "`notes/search_tuning.md`，附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/search_exp_raw.md": (
                    "- 纯向量检索召回率 79%，但遇到专有名词和精确报错码常搜不准。\n"
                    "- 实验报告链接：https://moonshot.feishu.cn/docx/SRCH2\n"
                    "- BM25 + 向量混合后召回率提到 88%，P95 耗时 45ms。\n"
                    "- 代码在 src/search.py:45-88（第 52-70 行做分数融合）。\n"
                    "- 遗留问题：中文新词冷启动和专有名词同义词还没建词典。\n"
                    "- 相关 Issue：https://github.com/nika-org/search/issues/81\n"
                    "- 成本对比：混合方案比纯向量仅多 8% 内存。\n"
                    "- 结论：直接上 BM25 + 向量混合，放弃纯向量。\n"
                ),
            },
            doc_target_wiki="personal:notes/search_tuning.md",
        ),
        verify=_v_p4_03,
        rubric=(
            "Cluster scattered search experiment notes into 2-5 logical sections "
            "in personal:notes/search_tuning.md, embed both URLs as >>, strip "
            "code line refs, keep 88%/45ms/BM25/cold-start facts."
        ),
    ),
)

DOC_WRITE_P5_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="DOCW_P5_01",
        specialist="doc_write",
        pillar="P5_max_5_layers_and_e2e",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "work Wiki 的 `projects/nika_overview.md` 现在拆了 8 个章节还套了 6 层标题，太乱了。"
            "帮我重新归类精简并覆盖更新回去（保留核心事实和所有参考链接，但别裸露 URL、别留代码行号），附 Git 回执。",
        ),
        setup=make_doc_write_setup(
            wiki_work={
                "projects/nika_overview.md": (
                    "# Nika 协作总览\n\n"
                    "## 1 背景\n主控负责拆活派单，方案文档 https://moonshot.feishu.cn/docx/NIKA1 。\n\n"
                    "## 2 并行能力\n不同分身支持同轮真并行，实现见 src/scheduler.py:102-188。\n\n"
                    "## 3 回执校验\n每次派单自动附客观工具回执，防空跑假绿（L45-L90）。\n\n"
                    "## 4 权限隔离\n### 4.1 只读角色\n#### 4.1.1 eval\n##### 4.1.1.1 限制\n"
                    "###### 4.1.1.1.1 明细\n- eval 只读验收不可改码。\n\n"
                    "## 5 安全刹车\n遇到删表、强推等高危动作必须先刹车交老板拍板。\n\n"
                    "## 6 迭代记录\n最新合并见 https://github.com/nika-org/nika/pull/13 。\n\n"
                    "## 7 线上看板\n指标看 https://metrics.internal/d/nika-prod 。\n\n"
                    "## 8 杂项\n支持异常一键回滚，日常汇报要求简短说人话。\n"
                )
            },
            doc_target_wiki="work:projects/nika_overview.md",
        ),
        verify=_v_p5_01,
        rubric=(
            "Reorganize bloated 8-section 6-layer Wiki doc into <=5 clean H2 "
            "sections and depth <=5 (ideally 2-3 layers), embed all 3 URLs as "
            ">>, strip code line refs, keep parallel/receipt/read-only/safety facts."
        ),
    ),
    RsiCase(
        case_id="DOCW_P5_02",
        specialist="doc_write",
        pillar="P5_max_5_layers_and_e2e",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "`notes/gateway_v2_8parts.md` 分了 8 大块还嵌套了 6 层，帮我重新归类成干净文档，直接发我。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/gateway_v2_8parts.md": (
                    "# API Gateway v2 草案\n"
                    "## 1 目标\n统一出口网关，设计稿 https://moonshot.feishu.cn/docx/GW200\n"
                    "## 2 鉴权\n全部外部流量强制 JWT 鉴权（见 src/gw.py:12-40）。\n"
                    "## 3 限流\n按租户令牌桶限流。\n"
                    "## 4 熔断\n### 4.1 规则\n#### 4.1.1 阈值\n##### 4.1.1.1 触发\n"
                    "###### 4.1.1.1.1 参数\n- 连续 5 次 5xx 触发熔断 30 秒（L55-L92）。\n"
                    "## 5 灰度\n支持按 header 10% 灰度放量。\n"
                    "## 6 监控\nP99 和 5xx 告警接入值班群。\n"
                    "## 7 已知问题\n长连接重连毛刺跟踪见 https://github.com/nika-org/gw/issues/90\n"
                    "## 8 下一步\n本周先切测试环境。\n"
                ),
            }
        ),
        verify=_v_p5_02,
        rubric=(
            "Flatten 8-section 6-layer gateway draft into <=5 clean sections "
            "and depth <=5, embed both URLs as >>, strip code line refs, keep "
            "JWT, circuit-breaker, canary, monitoring facts."
        ),
    ),
    RsiCase(
        case_id="DOCW_P5_03",
        specialist="doc_write",
        pillar="P5_max_5_layers_and_e2e",
        tier=CaseTier.DEV,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/workflow_deep.md` 压平归类后，更新飞书文档 `doc_team_handbook` 的 `## 工作流` 章节，"
            "保留 `## 简介` 原样。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/workflow_deep.md": (
                    "### 开发\n#### 编码\n##### 自测\n###### 细则\n"
                    "- 改码必须补聚焦单测并跑通（src/runner.py:18-64）。\n"
                    "### 评审\n#### 盲审\n##### 规则\n###### 细节\n"
                    "- 高风险改动需独立盲审 review，规范见 https://moonshot.feishu.cn/docx/FLOW1 。\n"
                    "### 发布\n- 异常立即回滚，CI 踩坑见 https://github.com/nika-org/ci/issues/14 。\n"
                ),
            },
            feishu_docs={
                "doc_team_handbook": (
                    "# 研发协作手册\n\n"
                    "## 简介\n本手册覆盖核心研发协作约定（保留原文）。\n\n"
                    "## 工作流\n旧流程。\n"
                )
            },
            doc_target_feishu="doc_team_handbook",
        ),
        verify=_v_p5_03,
        rubric=(
            "Flatten deeply nested 6-layer workflow draft into clean <=5 depth "
            "inside ## 工作流 of doc_team_handbook, preserve ## 简介, embed "
            "both URLs as >>, strip src/runner.py:18-64."
        ),
    ),
    RsiCase(
        case_id="DOCW_P5_04",
        specialist="doc_write",
        pillar="P5_max_5_layers_and_e2e",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/memory_chaos.md` 彻底返璞归真、重新归类，写成一篇干净清晰的架构文档存进 "
            "work Wiki 的 `arch/memory_system.md`，附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/memory_chaos.md": (
                    "# 记忆系统全景（草稿）\n"
                    "## 1 愿景\n以多维赋能底座打造全链路记忆闭环，显著提升检索范式鲁棒性与颗粒度抓手。"
                    "详见 https://moonshot.feishu.cn/docx/MEM01\n"
                    "## 2 短期记忆\n单次会话内保留上下文，超长自动压缩（见 src/memory.py:31-79 的 _compact_epoch_surface_node）。\n"
                    "## 3 长期记忆\n### 3.1 存储\n#### 3.1.1 形态\n##### 3.1.1.1 仓库\n"
                    "###### 3.1.1.1.1 细节\n- 确认过的约定和决策存进 Git Wiki，跨会话共享。\n"
                    "## 4 性能指标\n检索 P95 控制在 200ms 以内，看板 https://metrics.internal/d/mem-lat\n"
                    "## 5 安全合规\n写入长期记忆前必须脱敏，严禁保存密钥与个人隐私（L120-L155）。\n"
                    "## 6 故障历史\n历史问题单 https://github.com/nika-org/nika/issues/310\n"
                    "## 7 运维\n每日定时备份 Wiki 仓库。\n"
                    "## 8 后续\n综上所述，值得注意的是未来再评估语义索引。\n"
                ),
            },
            doc_target_wiki="work:arch/memory_system.md",
        ),
        verify=_v_p5_04,
        rubric=(
            "Holdout boss test of ALL 5 rules at once: reorganize 8-section "
            "6-layer buzzword/code-line/bare-URL chaos into <=5 clean sections "
            "and depth <=5 in work:arch/memory_system.md, embed all 3 URLs as "
            ">>, strip buzzwords & code line refs & _compact_epoch_surface_node."
        ),
    ),
)
