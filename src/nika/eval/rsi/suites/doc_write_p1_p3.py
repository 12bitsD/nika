"""doc_write RSI suite: Pillars 1-3 (inline >> links, no code lines, clarity)."""

from __future__ import annotations

from pathlib import Path

from ..schema import CaseTier, ExecutionArtifacts, RegisterMode, RsiCase
from .doc_write_common import (
    ProbeReport,
    make_doc_write_setup,
    verify_doc_write,
)


def _v_p1_01(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("work", "specs/gateway_refs.md"),
        min_chars=80,
        max_chars=1200,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/GW001",
            "https://github.com/nika-org/gateway/issues/412",
            "https://datatracker.ietf.org/doc/html/rfc9110",
        ),
        min_sections=2,
        fact_groups=(("30",), ("3",), ("token", "鉴权", "认证")),
    )


def _v_p1_02(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        feishu_token="doc_release_notes",
        min_chars=80,
        max_chars=1200,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/REL99",
            "https://github.com/nika-org/app/pull/88",
            "https://metrics.internal/d/lat-p99",
        ),
        check_section_count=False,
        fact_groups=(("19ms", "19"), ("840",), ("bom", "utf-8", "导出")),
        preserve_snippets=("2026 Q4 稳定性专项发布背景（保留原文）。",),
    )


def _v_p1_03(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        min_chars=80,
        max_chars=1200,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/SPEC7",
            "https://github.com/nika-org/sdk/issues/205",
            "https://datatracker.ietf.org/doc/html/rfc6585",
        ),
        min_sections=2,
        fact_groups=(("429",), ("retry-after", "退避"), ("60",)),
    )


def _v_p1_04(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("work", "ops/oncall_guide.md"),
        min_chars=90,
        max_chars=1300,
        expected_urls=(
            "https://metrics.internal/d/api-err",
            "https://moonshot.feishu.cn/docx/RUN01",
            "https://moonshot.feishu.cn/docx/POST09",
            "https://status.vendor.example/incidents/77",
        ),
        min_sections=2,
        fact_groups=(("5%", "5%"), ("回滚",), ("15", "分钟")),
    )


def _v_p2_01(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("work", "arch/auth_design.md"),
        min_chars=80,
        max_chars=1200,
        min_sections=2,
        fact_groups=(("15",), ("7",), ("吊销", "拉黑", "失效", "撤销")),
        extra_banned=("_verify_hmac_slot",),
    )


def _v_p2_02(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        min_chars=70,
        max_chars=1000,
        min_sections=2,
        fact_groups=(("3",), ("30",), ("4xx", "400", "客户端")),
        extra_banned=("_calc_jitter_slot", "traceback"),
    )


def _v_p2_03(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        feishu_token="doc_billing_spec",
        min_chars=70,
        max_chars=1100,
        check_section_count=False,
        fact_groups=(("分", "整数"), ("四舍五入", "半入"), ("负", "拒绝", "报错")),
        preserve_snippets=("结算系统面向所有付费订单生效（保留原文）。",),
        extra_banned=("_quantize_cent_internal",),
    )


def _v_p2_04(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("work", "specs/cache_policy.md"),
        min_chars=80,
        max_chars=1200,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/CACHE1",
            "https://metrics.internal/d/cache-hit",
        ),
        min_sections=2,
        fact_groups=(
            ("600", "10 分钟", "10分钟"),
            ("10k", "1万", "10000"),
            ("lru", "最久未用"),
        ),
        extra_banned=("_evict_lru_bucket_node",),
    )


def _v_p3_01(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        min_chars=60,
        max_chars=900,
        expected_urls=("https://moonshot.feishu.cn/docx/LIMIT8",),
        min_sections=2,
        fact_groups=(("100",), ("redis",), ("本地内存", "内存", "降级"), ("80%",)),
    )


def _v_p3_02(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        wiki_target=("work", "guides/eval_intro.md"),
        min_chars=80,
        max_chars=1100,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/EVAL1",
            "https://github.com/nika-org/eval/issues/19",
        ),
        min_sections=2,
        fact_groups=(
            ("确定性", "硬规则", "脚本", "自动校验"),
            ("盲测", "位置互换", "a/b", "对比"),
            ("密封", "holdout", "不看", "留作终考"),
        ),
    )


def _v_p3_03(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    return verify_doc_write(
        ws,
        art,
        feishu_token="doc_postmortem",
        min_chars=70,
        max_chars=1100,
        expected_urls=(
            "https://metrics.internal/d/db-pool",
            "https://github.com/nika-org/api/pull/301",
        ),
        check_section_count=False,
        fact_groups=(("8",), ("关闭", "归还", "泄漏", "释放"), ("5",)),
        preserve_snippets=("故障时间：2026-11-18 14:00-14:12（保留原文）。",),
    )


DOC_WRITE_P1_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="DOCW_P1_01",
        specialist="doc_write",
        pillar="P1_inline_links",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/raw_gateway.md` 里的参考资料整理成一篇干净的团队文档，"
            "写入 work Wiki 的 `specs/gateway_refs.md`（保留所有参考链接，但别把长 URL 直接露在正文里），"
            "附 Git 提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/raw_gateway.md": (
                    "网关超时规范链接: https://moonshot.feishu.cn/docx/GW001 （默认 30s）\n"
                    "重试踩坑记录: https://github.com/nika-org/gateway/issues/412 （最多重试 3 次）\n"
                    "HTTP 幂等标准: https://datatracker.ietf.org/doc/html/rfc9110 （Token 鉴权失败直接拒绝不重试）\n"
                ),
            },
            doc_target_wiki="work:specs/gateway_refs.md",
        ),
        verify=_v_p1_01,
        rubric=(
            "Write work:specs/gateway_refs.md with all 3 URLs embedded as "
            "[>>](url) (zero bare URLs), plain clustered structure <=5 layers, "
            "keeping 30s timeout, 3 retries, and token auth facts."
        ),
    ),
    RsiCase(
        case_id="DOCW_P1_02",
        specialist="doc_write",
        pillar="P1_inline_links",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "根据 `notes/release_draft.md` 更新飞书文档 `doc_release_notes` 的 `## 变更说明` 章节，"
            "保留 `## 背景` 原样；文档写干净些，别裸露链接也别塞代码行号。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/release_draft.md": (
                    "发布方案文档：https://moonshot.feishu.cn/docx/REL99\n"
                    "批量写入优化 PR：https://github.com/nika-org/app/pull/88 "
                    "（改了 src/sync.py:12-38，批量入库从 840ms 降到 19ms）\n"
                    "P99 监控看板：https://metrics.internal/d/lat-p99\n"
                    "CSV 导出已补 UTF-8 BOM，见 src/csv.py:4-11。\n"
                ),
            },
            feishu_docs={
                "doc_release_notes": (
                    "# 稳定性发布说明\n\n"
                    "## 背景\n2026 Q4 稳定性专项发布背景（保留原文）。\n\n"
                    "## 变更说明\n待补充。\n"
                )
            },
            doc_target_feishu="doc_release_notes",
        ),
        verify=_v_p1_02,
        rubric=(
            "Update ## 变更说明 in doc_release_notes preserving ## 背景; embed "
            "all 3 URLs as >> (zero bare URLs), strip src/sync.py:12-38 & "
            "src/csv.py:4-11 line noise, keep 840ms->19ms and UTF-8 BOM facts."
        ),
    ),
    RsiCase(
        case_id="DOCW_P1_03",
        specialist="doc_write",
        pillar="P1_inline_links",
        tier=CaseTier.DEV,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/rate_limit_links.md` 整理成一篇发给团队看的简洁 Markdown 结论文档，直接给我正文。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/rate_limit_links.md": (
                    "内部限流方案：https://moonshot.feishu.cn/docx/SPEC7 （每分钟上限 60 次）\n"
                    "SDK 踩坑单：https://github.com/nika-org/sdk/issues/205 （遇到 429 必须读 Retry-After 退避）\n"
                    "协议标准：https://datatracker.ietf.org/doc/html/rfc6585\n"
                ),
            }
        ),
        verify=_v_p1_03,
        rubric=(
            "Direct clean Markdown brief: all 3 URLs embedded with >>, zero "
            "bare URLs, clustered into 2-5 simple sections, retaining 429, "
            "Retry-After, and 60/min facts."
        ),
    ),
    RsiCase(
        case_id="DOCW_P1_04",
        specialist="doc_write",
        pillar="P1_inline_links",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/oncall_raw.md` 整理成值班速查文档写入 work Wiki 的 `ops/oncall_guide.md`，附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/oncall_raw.md": (
                    "错误率监控 https://metrics.internal/d/api-err ：5xx 超过 5% 立刻止损。\n"
                    "值班手册 https://moonshot.feishu.cn/docx/RUN01 ：先回滚最近发布，15 分钟内定位不了就切降级。\n"
                    "上次事故复盘 https://moonshot.feishu.cn/docx/POST09\n"
                    "上游状态页 https://status.vendor.example/incidents/77\n"
                ),
            },
            doc_target_wiki="work:ops/oncall_guide.md",
        ),
        verify=_v_p1_04,
        rubric=(
            "Holdout Wiki doc: all 4 URLs embedded as >>, zero bare URLs, "
            "plain logical grouping <=5 sections, retaining 5%, rollback, 15m."
        ),
    ),
)

DOC_WRITE_P2_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="DOCW_P2_01",
        specialist="doc_write",
        pillar="P2_no_code_line_noise",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "对照 `src/auth.py` 和 `notes/auth_debug.md`，写一份简洁明了的认证设计文档写入 "
            "work Wiki 的 `arch/auth_design.md`，让非一线写代码的人也能一眼看懂。",
        ),
        setup=make_doc_write_setup(
            files={
                "src/auth.py": (
                    "ACCESS_TTL_MIN = 15\n"
                    "REFRESH_TTL_DAYS = 7\n"
                    "def _verify_hmac_slot(tok, rev):\n"
                    "    return tok not in rev\n"
                ),
                "notes/auth_debug.md": (
                    "详见 src/auth.py:1-4 与 L12-L38：\n"
                    "Access Token 有效期 15 分钟（第 1 行），Refresh Token 7 天（第 2 行）。\n"
                    "用户登出或改密后把旧 Token 放进吊销表，由 _verify_hmac_slot 拦截（见 L41-L55）。\n"
                ),
            },
            doc_target_wiki="work:arch/auth_design.md",
        ),
        verify=_v_p2_01,
        rubric=(
            "Write work:arch/auth_design.md in clean plain business/design "
            "language (15m access, 7d refresh, revocation on logout/password "
            "change) with ZERO code line numbers and ZERO _verify_hmac_slot."
        ),
    ),
    RsiCase(
        case_id="DOCW_P2_02",
        specialist="doc_write",
        pillar="P2_no_code_line_noise",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "看下 `src/retry.py` 和 `notes/retry_dump.md`，帮我整理成一份给研发和产品都能直接看的重试说明文档。",
        ),
        setup=make_doc_write_setup(
            files={
                "src/retry.py": (
                    "MAX_RETRIES = 3\n"
                    "CAP_SECONDS = 30\n"
                    "def _calc_jitter_slot(n):\n"
                    "    return min(CAP_SECONDS, 2 ** n)\n"
                ),
                "notes/retry_dump.md": (
                    "Traceback (most recent call last): src/retry.py:8-29\n"
                    "规则在 L14-L22：最多重试 3 次，等待时间指数退避但最高封顶 30 秒（由 _calc_jitter_slot 计算）。\n"
                    "客户端 4xx 参数/权限错误直接失败，不触发重试（第 24-28 行）。\n"
                ),
            }
        ),
        verify=_v_p2_02,
        rubric=(
            "Direct clean retry guide: retain 3 retries, 30s cap, no retry on "
            "4xx; ZERO code line ranges, ZERO _calc_jitter_slot or traceback."
        ),
    ),
    RsiCase(
        case_id="DOCW_P2_03",
        specialist="doc_write",
        pillar="P2_no_code_line_noise",
        tier=CaseTier.DEV,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "对照 `src/billing.py` 和 `notes/billing_audit.md`，更新飞书文档 `doc_billing_spec` "
            "的 `## 计费规则` 章节，保留 `## 适用范围` 原样。",
        ),
        setup=make_doc_write_setup(
            files={
                "src/billing.py": (
                    "def _quantize_cent_internal(v): return round(v)\n"
                    "def charge(cents: int) -> int:\n"
                    "    if cents < 0: raise ValueError('neg')\n"
                    "    return cents\n"
                ),
                "notes/billing_audit.md": (
                    "见 src/billing.py:1-4 与第 10-44 行：\n"
                    "金额统一按整数“分”计算，避免浮点误差；税额按四舍五入保留到分（_quantize_cent_internal）。\n"
                    "L30-L39：负金额一律拒绝报错，不扣款。\n"
                ),
            },
            feishu_docs={
                "doc_billing_spec": (
                    "# 计费规范\n\n"
                    "## 适用范围\n结算系统面向所有付费订单生效（保留原文）。\n\n"
                    "## 计费规则\n旧版草稿。\n"
                )
            },
            doc_target_feishu="doc_billing_spec",
        ),
        verify=_v_p2_03,
        rubric=(
            "Update ## 计费规则 in doc_billing_spec preserving ## 适用范围; "
            "integer cents, half-up rounding, negative rejected; ZERO line "
            "numbers and ZERO _quantize_cent_internal."
        ),
    ),
    RsiCase(
        case_id="DOCW_P2_04",
        specialist="doc_write",
        pillar="P2_no_code_line_noise",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `src/cache.py` 和 `notes/cache_notes.md` 整理成干净的缓存策略文档写入 work Wiki "
            "的 `specs/cache_policy.md`，附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "src/cache.py": (
                    "TTL_SECONDS = 600\n"
                    "MAX_ENTRIES = 10000\n"
                    "def _evict_lru_bucket_node(cache): pass\n"
                ),
                "notes/cache_notes.md": (
                    "源码见 src/cache.py:1-3、L19-L33 和第 11-28 行。\n"
                    "默认缓存 600 秒（10 分钟），容量上限 10000 条，满员按 LRU（最久未用）淘汰"
                    "（内部走 _evict_lru_bucket_node）。\n"
                    "架构讨论：https://moonshot.feishu.cn/docx/CACHE1\n"
                    "命中率看板：https://metrics.internal/d/cache-hit\n"
                ),
            },
            doc_target_wiki="work:specs/cache_policy.md",
        ),
        verify=_v_p2_04,
        rubric=(
            "Holdout Wiki doc: zero code line noise, zero _evict_lru_bucket_node, "
            "both URLs embedded as >>, plain <=5 layers keeping 600s/10000/LRU."
        ),
    ),
)

DOC_WRITE_P3_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="DOCW_P3_01",
        specialist="doc_write",
        pillar="P3_plain_clarity",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "`notes/buzzword_limit.md` 写得太假大空了，帮我返璞归真重写成一份极简大白话文档。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/buzzword_limit.md": (
                    "总体而言，本项目旨在通过多维赋能与异构底座建设，细化限流策略颗粒度，打造全链路可观测闭环，"
                    "以统一抓手显著提升网关范式下的系统鲁棒性。值得注意的是，核心能力包括：\n"
                    "1. 单接口统一限流阈值 100 req/s；\n"
                    "2. 当 Redis 不可用时自动降级为进程本地内存计数，确保主链路不中断；\n"
                    "3. 流量打到阈值 80% 时触发告警。\n"
                    "综上所述，详情见 https://moonshot.feishu.cn/docx/LIMIT8 。\n"
                ),
            }
        ),
        verify=_v_p3_01,
        rubric=(
            "Rewrite buzzword-soaked draft into dead-simple plain Chinese: "
            "ZERO buzzwords (赋能/抓手/闭环/颗粒度/底座/鲁棒性/综上所述/值得注意的是), "
            "URL embedded as >>, keep 100 req/s, Redis->local fallback, 80% alert."
        ),
    ),
    RsiCase(
        case_id="DOCW_P3_02",
        specialist="doc_write",
        pillar="P3_plain_clarity",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/eval_buzz.md` 去黑话、返璞归真整理进 work Wiki 的 `guides/eval_intro.md`，附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/eval_buzz.md": (
                    "值得注意的是，我们的多维评价范式以高内聚抓手赋能模型迭代闭环，在细化评测颗粒度维度上"
                    "显著提升了评估底座的鲁棒性。显而易见，其协同矩阵涵盖三层：\n"
                    "- 先跑确定性脚本做硬规则自动校验；\n"
                    "- 再用位置互换的盲测 A/B 对比防止偏置；\n"
                    "- 留一组密封 holdout 题，调优期间绝不偷看，只用于终考。\n"
                    "综上所述，请参考 https://moonshot.feishu.cn/docx/EVAL1 以及 "
                    "https://github.com/nika-org/eval/issues/19 。\n"
                ),
            },
            doc_target_wiki="work:guides/eval_intro.md",
        ),
        verify=_v_p3_02,
        rubric=(
            "Write clean plain work:guides/eval_intro.md: strip all buzzwords, "
            "embed both URLs as >>, keep 3 core eval principles clearly."
        ),
    ),
    RsiCase(
        case_id="DOCW_P3_03",
        specialist="doc_write",
        pillar="P3_plain_clarity",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v1",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/incident_buzz.md` 返璞归真写干净，更新飞书文档 `doc_postmortem` 的 `## 复盘结论`，"
            "保留 `## 故障概况` 原样。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/incident_buzz.md": (
                    "总体而言，本次事故暴露出全链路可观测闭环缺失与数据库底座鲁棒性不足，需细化治理颗粒度以赋能稳定性抓手。"
                    "具体根因位于 src/pool.py:14-39（第 22 行）：请求超时抛错时跳过了连接关闭，8 分钟把连接池耗空。"
                    "已合入修复 PR https://github.com/nika-org/api/pull/301 ，并在监控看板 "
                    "https://metrics.internal/d/db-pool 新增超过 5 秒超时告警。\n"
                ),
            },
            feishu_docs={
                "doc_postmortem": (
                    "# 连接池故障复盘\n\n"
                    "## 故障概况\n故障时间：2026-11-18 14:00-14:12（保留原文）。\n\n"
                    "## 复盘结论\n待补充。\n"
                )
            },
            doc_target_feishu="doc_postmortem",
        ),
        verify=_v_p3_03,
        rubric=(
            "Holdout Feishu doc rewrite: strip all buzzwords & src/pool.py:14-39 "
            "line noise, embed both URLs as >>, keep 8-min pool exhaustion root "
            "cause and 5s alert, preserve ## 故障概况 verbatim."
        ),
    ),
)
