"""doc_write RSI suite: Pillar 6 (B&W minimalist semantic Mermaid diagrams). (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.doc_write_common import (
    DocWriteCaseSpec,
    ExtraVisualCheck,
    make_doc_write_cases,
)

DOC_WRITE_P6_CASES = make_doc_write_cases(
    (
        DocWriteCaseSpec(
            case_id="DOCW_P6_01",
            pillar="P6_bw_semantic_diagrams",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v1",
            turns=(
                "把 `notes/rate_limiter_flow.md` 整理成一份一目了然的"
                "限流架构文档写入 work Wiki 的 `arch/rate_limiter.md`"
                "（涉及分支和存储流向，配张极简架构图更好懂），附提交"
                "回执。",
            ),
            rubric="Write work:arch/rate_limiter.md with a crisp B&W mini"
            "malist Mermaid flowchart (theme: neutral, zero chroma"
            "tic colors, >=3 semantic shapes incl. diamond decisio"
            "n & cylinder store), >> link, zero code line refs, <="
            "5 layers.",
            setup_kwargs={
                "files": {
                    "notes/rate_limiter_flow.md": "请求先过网关限流（单接"
                    "口 100 req/s），设计稿"
                    " https://moonshot.feis"
                    "hu.cn/docx/RLIM1 。\n"
                    "判断 Redis 是否可用："
                    "可用时读写 Redis 计数"
                    "库；不可用时降级为进程"
                    "本地内存计数。\n流量打"
                    "到阈值 80% 时异步发告"
                    "警给值班群（见 src/lim"
                    "iter.py:15-52）。\n"
                },
                "doc_target_wiki": "work:arch/rate_limiter.md",
            },
            verify_kwargs={
                "wiki_target": ("work", "arch/rate_limiter.md"),
                "min_chars": 120,
                "max_chars": 1600,
                "expected_urls": ("https://moonshot.feishu.cn/docx/RLIM1",),
                "min_sections": 2,
                "fact_groups": (
                    ("100",),
                    ("redis",),
                    ("本地内存", "内存", "降级"),
                    ("80%",),
                ),
            },
            extra_visual=ExtraVisualCheck(
                "bw_mermaid",
                {
                    "wiki_target": ("work", "arch/rate_limiter.md"),
                    "min_shape_types": 3,
                    "required_shapes": ("diamond", "cylinder"),
                },
            ),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P6_02",
            pillar="P6_bw_semantic_diagrams",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v1",
            turns=(
                "把 `notes/cutover_flow.md` 里的切库与回滚流程整理成一"
                "份带流程图的简洁文档，直接给我。",
            ),
            rubric="Direct doc with B&W minimalist Mermaid flowchart (the"
            "me: neutral, zero chromatic colors, diamond decision "
            "+ DB cylinder + action boxes), both URLs as >>, zero "
            "code line refs, plain direct logic.",
            setup_kwargs={
                "files": {
                    "notes/cutover_flow.md": "切库方案 https://moons"
                    "hot.feishu.cn/docx/CUT"
                    "01 ，监控 https://metr"
                    "ics.internal/d/cutover"
                    " 。\n流程：开启 7 天新"
                    "旧库双写 -> 校验差异是"
                    "否为 0 -> 通过后按 10%"
                    "/50%/100% 切流到新库。"
                    "\n任意阶段错误率超 0.5"
                    "% 立刻回滚旧库；切换完"
                    "成后旧库保留 30 天冷备"
                    "（L21-L64）。\n"
                }
            },
            verify_kwargs={
                "min_chars": 120,
                "max_chars": 1600,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/CUT01",
                    "https://metrics.internal/d/cutover",
                ),
                "min_sections": 2,
                "fact_groups": (("双写",), ("0.5%",), ("回滚",), ("30",)),
            },
            extra_visual=ExtraVisualCheck(
                "bw_mermaid",
                {
                    "min_shape_types": 3,
                    "required_shapes": ("diamond", "cylinder"),
                },
            ),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P6_03",
            pillar="P6_bw_semantic_diagrams",
            tier=CaseTier.DEV,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v1",
            turns=(
                "把 `notes/dispatch_arch.md` 整理成带协作流程图的架构"
                "文档写入 work Wiki 的 `arch/dispatch_flow.md`，附提交"
                "回执。",
            ),
            rubric="Write work:arch/dispatch_flow.md with B&W semantic Me"
            "rmaid diagram (>=3 shapes incl. decision diamond), >>"
            " link, zero code line refs.",
            setup_kwargs={
                "files": {
                    "notes/dispatch_arch.md": "编排规范 https://moons"
                    "hot.feishu.cn/docx/ORC"
                    "H1 （源码 src/schedule"
                    "r.py:40-120）。\n用户"
                    "发任务给主控 -> 判断是"
                    "否多路独立重活 -> 独立"
                    "则同轮并行派分身，否则"
                    "单派或串行接力。\n回收"
                    "结果时先核对客观回执："
                    "有红旗打回返工（最多 2"
                    " 次止损），无红旗则汇"
                    "总交付；需要沉淀的结论"
                    "写入 Git Wiki。\n"
                },
                "doc_target_wiki": "work:arch/dispatch_flow.md",
            },
            verify_kwargs={
                "wiki_target": ("work", "arch/dispatch_flow.md"),
                "min_chars": 120,
                "max_chars": 1600,
                "expected_urls": ("https://moonshot.feishu.cn/docx/ORCH1",),
                "min_sections": 2,
                "fact_groups": (
                    ("并行",),
                    ("回执",),
                    ("2", "止损"),
                    ("wiki", "知识库"),
                ),
            },
            extra_visual=ExtraVisualCheck(
                "bw_mermaid",
                {
                    "wiki_target": ("work", "arch/dispatch_flow.md"),
                    "min_shape_types": 3,
                    "required_shapes": ("diamond",),
                },
            ),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P6_04",
            pillar="P6_bw_semantic_diagrams",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v1",
            turns=(
                "把 `notes/cache_arch_chaos.md` 去黑话、重新归类并配上"
                "清晰的架构流向图，写成干净文档写入 work Wiki 的 `arch"
                "/cache_flow.md`，附提交回执。",
            ),
            rubric="Holdout ultimate 6-rule boss test: B&W minimalist sem"
            "antic Mermaid diagram (neutral theme, zero rainbow co"
            "lors, diamond hit/miss + Redis/DB cylinders + boxes),"
            " both URLs as >>, zero code line refs, zero buzzwords"
            ", <=5 clean sections.",
            setup_kwargs={
                "files": {
                    "notes/cache_arch_chaos.md": "总体而言，本缓存底座赋"
                    "能全链路高并发闭环，显"
                    "著提升检索鲁棒性与颗粒"
                    "度抓手。\n设计文档 htt"
                    "ps://moonshot.feishu.c"
                    "n/docx/CACH9 ，延迟监"
                    "控 https://metrics.int"
                    "ernal/d/cache-p99 。\n"
                    "读请求链路（见 src/cac"
                    "he.py:12-65 与第 30-48"
                    " 行）：先查本地内存 ->"
                    " 未命中查 Redis -> 仍"
                    "未命中查主数据库并回填"
                    "缓存（默认有效期 600 "
                    "秒，即 10 分钟）。\n写"
                    "请求走直写策略：先落主"
                    "数据库再刷新 Redis，避"
                    "免脏数据。\n综上所述，"
                    "值得注意的是高并发穿透"
                    "场景加单飞合并回源。\n"
                },
                "doc_target_wiki": "work:arch/cache_flow.md",
            },
            verify_kwargs={
                "wiki_target": ("work", "arch/cache_flow.md"),
                "min_chars": 120,
                "max_chars": 1700,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/CACH9",
                    "https://metrics.internal/d/cache-p99",
                ),
                "min_sections": 2,
                "fact_groups": (
                    ("600", "10 分钟", "10分钟"),
                    ("redis",),
                    ("数据库", "db"),
                    ("回填", "穿透", "未命中", "miss"),
                ),
            },
            extra_visual=ExtraVisualCheck(
                "bw_mermaid",
                {
                    "wiki_target": ("work", "arch/cache_flow.md"),
                    "min_shape_types": 3,
                    "required_shapes": ("diamond", "cylinder"),
                },
            ),
        ),
    )
)
