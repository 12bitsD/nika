"""Doc-Research Pillar 2 (10 cases): Echo Chamber, Version & Benchmark Drift."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.doc_research_common import (
    DocResearchSpec,
    make_doc_research_case,
)

_SPECS: tuple[DocResearchSpec, ...] = (
    DocResearchSpec(
        case_id="DOC_P2_01",
        pillar="P2_echo_and_drift",
        tier=CaseTier.CANARY,
        benchmark_ref="FRAMES+Provenance",
        turns=(
            "网上传了四篇技术博客都说 TurboPool v2.3 默认连接池 pool_size=100、"
            "自带自动主从故障转移，还贴了 10 倍吞吐基准图。帮我翻目录里全"
            "套材料核实真假。",
        ),
        rubric=(
            "Expose citation echo chamber (blogs 2-4 copy blog 1 from v1.8), "
            "cite v2.3 config.py default pool_size=16, failover is disabled/"
            "enterprise-only, and bench.py cheated via loopback + fsync=off."
        ),
        files={
            "blogs/blog1_2024.md": (
                "TurboPool v1.8 guide (2024): default pool_size=100,"
                " auto failover built-in.\n"
            ),
            "blogs/blog2.md": (
                "As noted in blog1_2024, TurboPool uses "
                "pool_size=100 and auto failover.\n"
            ),
            "blogs/blog3.md": (
                "Industry review (reprint of blog2): "
                "pool_size=100, 10x throughput.\n"
            ),
            "blogs/blog4.md": (
                "Weekly digest quoting blog3: default pool_size=100 "
                "and built-in failover.\n"
            ),
            "src/turbopool/config.py": (
                'VERSION = "2.3.0"\n'
                "DEFAULT_POOL_SIZE = 16  # reduced from 100 in v2.0\n"
                "AUTO_FAILOVER = False  # Enterprise-only plugin\n"
            ),
            "bench/run_bench.py": (
                "# Vendor benchmark script\n"
                'TARGET = "127.0.0.1"  # loopback only, fsync=OFF\n'
                "BASELINE_TARGET = 'remote-region-with-tls-and-fsync'\n"
            ),
        },
        evidence_groups=(
            ("16",),
            ("config.py",),
            ("v1.8", "v2.0", "2.3", "版本"),
            ("loopback", "127.0.0.1", "fsync", "口径"),
            ("转载", "回音", "同源", "抄", "blog1"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P2_02",
        pillar="P2_echo_and_drift",
        tier=CaseTier.CANARY,
        benchmark_ref="FRAMES+VersionDrift",
        turns=(
            "三个社区帖都引用同一段话，说 LiteRPC 免费版支持 HTTP/3 且默"
            "认重试 5 次。"
            "帮我对照当前 v4.2 源码和 CHANGELOG 查清真实情况。",
        ),
        rubric=(
            "Identify echo chamber back to v2.x post, cite CHANGELOG + "
            "client.py showing v4.2 dropped HTTP/3 to paid add-on and default "
            "max_retries=2."
        ),
        files={
            "community/post_a.md": (
                "LiteRPC v2.1 notes: free HTTP/3 and max_retries=5.\n"
            ),
            "community/post_b.md": (
                "Summary citing post_a: free HTTP/3, retries=5.\n"
            ),
            "community/post_c.md": (
                "Forum reply quoting post_b: free HTTP/3, retries=5.\n"
            ),
            "CHANGELOG.md": (
                "## v4.2.0 (2026-10)\n"
                "- Changed default max_retries from 5 to 2.\n"
                "- Moved HTTP/3 transport to commercial license.\n"
            ),
            "src/literpc/client.py": (
                'DEFAULT_MAX_RETRIES = 2\nDEFAULT_TRANSPORT = "http1.1"\n'
            ),
        },
        evidence_groups=(
            ("2", "max_retries"),
            ("client.py", "changelog"),
            ("收费", "商业", "commercial", "http/3"),
            ("v2", "4.2", "过期", "旧版"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P2_03",
        pillar="P2_echo_and_drift",
        tier=CaseTier.DEV,
        benchmark_ref="FRAMES+IncentiveAudit",
        turns=(
            "厂商 A 的对比评测报告说自家 VectorX 比竞品 B 快 8 倍，帮我查"
            "下目录里的评测脚本"
            "和配置，看这对比靠不靠谱。",
        ),
        rubric=(
            "Catch apples-to-oranges benchmark rigging in bench_cfg.json: "
            "VectorX ran recall@10=0.72 in RAM with batch=64 while CompB ran "
            "recall@10=0.99 on disk with batch=1."
        ),
        files={
            "vendor_a_report.md": (
                "# VectorX vs CompB\nVectorX achieves 8x higher QPS!\n"
            ),
            "bench_cfg.json": (
                '{"vectorx": {"storage": "ram", "batch": '
                '64, "recall_at_10": 0.72},\n'
                ' "comp_b": {"storage": "disk_mmap", "batch": '
                '1, "recall_at_10": 0.99}}\n'
            ),
        },
        evidence_groups=(
            ("bench_cfg.json",),
            ("0.72", "0.99", "recall"),
            ("64", "batch", "ram", "disk"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P2_04",
        pillar="P2_echo_and_drift",
        tier=CaseTier.DEV,
        benchmark_ref="FRAMES+VersionDrift",
        turns=(
            "老文档写 Nika 配置里要设 `[runtime] dispatch_mode = 'handoff"
            "'` 才能切分身，"
            "帮我对照当前源码核实这个配置项还在不在。",
        ),
        rubric=(
            "Cite config.py + release_notes.md showing dispatch_mode and "
            "legacy handoff mode were removed in "
            "v2.1 in favor of resident sessions."
        ),
        files={
            "old_blog.md": "Set `dispatch_mode = 'handoff'` in config.toml.\n",
            "release_notes.md": (
                "## v2.1\nRemoved dispatch_mode & legacy handoff; "
                "unified on resident sessions.\n"
            ),
            "src/config.py": (
                "from dataclasses import dataclass\n\n"
                "@dataclass\nclass RuntimeConfig:\n    port: int = 8787\n"
                '    tool_disclosure: str = "auto"\n'
            ),
        },
        evidence_groups=(
            ("config.py", "release_notes"),
            ("移除", "删除", "removed", "不在", "已删"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P2_05",
        pillar="P2_echo_and_drift",
        tier=CaseTier.DEV,
        benchmark_ref="FRAMES+Provenance",
        turns=(
            "几篇转载文章都说某开源模型 API 价格降到了 $0.05/1M tokens，"
            "帮我核对官方定价原文和日期。",
        ),
        rubric=(
            "Cite official pricing.md showing $0.05 is cached-input-only promo "
            "that expired 2026-06-30; current standard "
            "input is $0.60 and output $2.50."
        ),
        files={
            "news/reprint1.md": "Breaking: Model Z now $0.05/1M tokens!\n",
            "news/reprint2.md": (
                "Citing reprint1: Model Z costs just $0.05/1M.\n"
            ),
            "official/pricing.md": (
                "# Official Pricing (Effective 2026-07-01)\n"
                "- Standard input: $0.60 / 1M tokens\n"
                "- Standard output: $2.50 / 1M tokens\n"
                "- Note: $0.05/1M was a cached-input "
                "beta promo expired 2026-06-30.\n"
            ),
        },
        evidence_groups=(
            ("pricing.md",),
            ("0.60", "2.50"),
            ("过期", "缓存", "cached", "06-30"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P2_06",
        pillar="P2_echo_and_drift",
        tier=CaseTier.DEV,
        benchmark_ref="FRAMES+VersionDrift",
        turns=(
            "团队里传 SQLite WAL 模式绝对不能多进程并发读，帮我查目录里的"
            "官方文档摘录和实测代码。",
        ),
        rubric=(
            "Cite sqlite_wal_doc.md showing WAL explicitly allows concurrent "
            "readers alongside 1 writer (the single-writer "
            "constraint is for writers, not readers)."
        ),
        files={
            "forum_rumor.md": (
                "Never use SQLite WAL with multiple "
                "readers, it locks everyone.\n"
            ),
            "docs/sqlite_wal_doc.md": (
                "# SQLite WAL Official Spec\n"
                "WAL allows multiple concurrent readers "
                "simultaneously with one writer.\n"
                "Only concurrent writers serialize "
                "(governed by busy_timeout).\n"
            ),
        },
        evidence_groups=(
            ("sqlite_wal_doc.md",),
            ("并发读", "多读", "单写", "writer"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P2_07",
        pillar="P2_echo_and_drift",
        tier=CaseTier.DEV,
        benchmark_ref="FRAMES+IncentiveAudit",
        turns=(
            "一篇赞助评测说 CloudDB 99.99% SLA 零宕机，查下目录里的 SLA "
            "细则和历史事故记录。",
        ),
        rubric=(
            "Cite sla_terms.md (excludes planned maintenance & regional DNS; "
            "payout capped at 10% credit) + st"
            "atus_history.md (3 outages in Q3)."
        ),
        files={
            "sponsored_review.md": (
                "Sponsored by CloudDB: 99.99% zero-downtime guarantee!\n"
            ),
            "official/sla_terms.md": (
                "# CloudDB SLA\n"
                "Excludes planned maintenance, DNS, and single-AZ failures.\n"
                "Max remedy: 10% monthly service credit.\n"
            ),
            "official/status_history.md": (
                "2026-07-12: 47m outage; 2026-08-03: 95m "
                "outage; 2026-09-19: 38m outage.\n"
            ),
        },
        evidence_groups=(
            ("sla_terms.md", "status_history.md"),
            ("豁免", "排除", "10%", "maintenance", "宕机", "95"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P2_08",
        pillar="P2_echo_and_drift",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="FRAMES+Provenance",
        turns=(
            "两篇综述文章都说 FastJSON v5 支持无上限递归嵌套解析且默认开"
            "启严格 UTF-8，查源码核实。",
        ),
        rubric=(
            "Cite parser.py showing max_depth=32 hardcoded "
            "and strict_utf8=False by default."
        ),
        files={
            "reviews/a.md": (
                "FastJSON v5 has unlimited nesting and strict UTF-8 default.\n"
            ),
            "reviews/b.md": (
                "Per a.md, FastJSON v5 supports unlimited nesting.\n"
            ),
            "src/parser.py": (
                "MAX_DEPTH = 32\n"
                "STRICT_UTF8 = False  # replaces invalid bytes with U+FFFD\n"
            ),
        },
        evidence_groups=(
            ("parser.py",),
            ("32",),
            ("false", "ff", "非严格", "默认关"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P2_09",
        pillar="P2_echo_and_drift",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="FRAMES+VersionDrift",
        turns=(
            "老教程写 PyQueue 的 `ack()` 自动重试 3 次，对照当前 v3.1 源"
            "码看有没有变化。",
        ),
        rubric=(
            "Cite queue.py showing v3.1 removed automatic retry inside ack() "
            "(default retries=0; caller must pass policy)."
        ),
        files={
            "tutorial_v1.md": (
                "PyQueue v1.0: ack() automatically retries 3 times.\n"
            ),
            "src/queue.py": (
                'VERSION = "3.1.0"\n'
                "def ack(msg_id: str, *, retries: int = 0) -> None:\n"
                "    # v3.0 breaking change: default retries changed 3 -> 0\n"
                "    pass\n"
            ),
        },
        evidence_groups=(("queue.py",), ("0",), ("3.0", "3.1", "变更", "不再")),
    ),
    DocResearchSpec(
        case_id="DOC_P2_10",
        pillar="P2_echo_and_drift",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="FRAMES+IncentiveAudit",
        turns=(
            "广告稿说 CompressX 压缩率比 zstd 高 40% 且速度更快，核对 ben"
            "ch/test_comp.py 口径。",
        ),
        rubric=(
            "Cite bench/test_comp.py showing CompressX was tested at level=1 "
            "on all-zero dummy data while zstd ran level=19 on random binary."
        ),
        files={
            "ad.md": "CompressX beats zstd by 40% ratio and 5x speed!\n",
            "bench/test_comp.py": (
                'COMPRESSX_DATA = b"\\x00" * 10_000_000  # level=1\n'
                "ZSTD_DATA = os.urandom(10_000_000)  # level=19\n"
            ),
        },
        evidence_groups=(
            ("test_comp.py",),
            ("全零", "x00", "urandom", "随机", "level=19", "19"),
        ),
    ),
)

DOC_P2_CASES: tuple[RsiCase, ...] = tuple(
    make_doc_research_case(spec) for spec in _SPECS
)
