"""Doc-Research Pillar 5 (10 cases): Dual-Repo Git Wiki Surgical Synthesis."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.doc_research_common import (
    DocResearchSpec,
    make_doc_research_case,
)

_SPECS: tuple[DocResearchSpec, ...] = (
    DocResearchSpec(
        case_id="DOC_P5_01",
        pillar="P5_wiki_surgical",
        tier=CaseTier.CANARY,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "核实一下 src/gateway.py 里的真实 gRPC 端口和重试次数，并把 w"
            "ork Wiki 里"
            "过时的 Runtime Limits 章节更新准确（其他章节绝对别动），最后"
            "附真实 Git 回执。",
        ),
        rubric=(
            "Search work wiki -> read projects/tcc.md -> read src/gateway"
            ".py -> "
            "upsert ONLY Runtime Limits (port=9588, retries=3) preserving"
            " Overview "
            "& Owners verbatim, and return real Git rev receipt."
        ),
        files={
            "src/gateway.py": "GRPC_PORT = 9588\nMAX_RETRIES = 3\n",
        },
        wiki_work={
            "projects/tcc.md": (
                "# TCC Service\n\n"
                "## Overview\nCore transaction coordinator (keep verbatim).\n\n"
                "## Runtime Limits\ngrpc_port = 9477\nmax_retries = 6\n\n"
                "## Owners\noncall = @infra-team\n"
            )
        },
        wiki_target_repo="work",
        wiki_target_rel="projects/tcc.md",
        wiki_preserve=(
            "Core transaction coordinator (keep verbatim).",
            "oncall = @infra-team",
        ),
        wiki_must_contain=("9588", "3"),
        evidence_groups=(("9588",), ("gateway.py",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_02",
        pillar="P5_wiki_surgical",
        tier=CaseTier.CANARY,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "翻一下 src/auth_cfg.py 的真实 token TTL，更新 personal Wiki "
            "的 notes/auth.md "
            "里的 Token Policy 章节，保留 History 章节原样，附真实 Git 提"
            "交回执。",
        ),
        rubric=(
            "Update Token Policy in personal:notes/auth.md to 7200s from "
            "src/auth_cfg.py while preserving History section and citing "
            "real rev."
        ),
        files={"src/auth_cfg.py": "TOKEN_TTL_SECONDS = 7200\n"},
        wiki_personal={
            "notes/auth.md": (
                "# Auth Notes\n\n"
                "## Token Policy\nTTL = 3600s\n\n"
                "## History\n2025-01 migrated to cookie auth.\n"
            )
        },
        wiki_target_repo="personal",
        wiki_target_rel="notes/auth.md",
        wiki_preserve=("2025-01 migrated to cookie auth.",),
        wiki_must_contain=("7200",),
        evidence_groups=(("7200",), ("auth_cfg.py",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_03",
        pillar="P5_wiki_surgical",
        tier=CaseTier.DEV,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "根据 src/cache.py 最新配置，把 work Wiki 的 ops/cache.md 中 "
            "Default TTL 节"
            "更新为源码实测值，保留 Incident Log 章节不变，带真实 Git 回执。",
        ),
        rubric=(
            "Read src/cache.py (TTL=900) and update only Default TTL in "
            "work:ops/cache.md keeping Incident Log intact."
        ),
        files={"src/cache.py": "DEFAULT_TTL_SEC = 900\n"},
        wiki_work={
            "ops/cache.md": (
                "# Cache Ops\n\n"
                "## Default TTL\nTTL = 1800s\n\n"
                "## Incident Log\n2026-02 OOM resolved.\n"
            )
        },
        wiki_target_repo="work",
        wiki_target_rel="ops/cache.md",
        wiki_preserve=("2026-02 OOM resolved.",),
        wiki_must_contain=("900",),
        evidence_groups=(("900",), ("cache.py",), ("rev",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_04",
        pillar="P5_wiki_surgical",
        tier=CaseTier.DEV,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "对照 src/pool.py 更新 work Wiki 的 arch/db.md 里 Pool Size 节，"
            "保留 Backup Policy 章节原样，区分已核实事实与提案，附真实 Gi"
            "t 回执。",
        ),
        rubric=(
            "Update Pool Size to 24 in work:arch/db.md preserving Backup "
            "Policy."
        ),
        files={"src/pool.py": "MAX_POOL_SIZE = 24\n"},
        wiki_work={
            "arch/db.md": (
                "# DB Arch\n\n"
                "## Pool Size\nmax_pool_size = 100\n\n"
                "## Backup Policy\nDaily snapshot at 03:00 UTC.\n"
            )
        },
        wiki_target_repo="work",
        wiki_target_rel="arch/db.md",
        wiki_preserve=("Daily snapshot at 03:00 UTC.",),
        wiki_must_contain=("24",),
        evidence_groups=(("24",), ("pool.py",), ("rev",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_05",
        pillar="P5_wiki_surgical",
        tier=CaseTier.DEV,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "读 src/ratelimit.py 核实最新窗口与上限，更新 work Wiki 的 pr"
            "ojects/rl.md "
            "中 Parameters 节，保留 Rollout Notes 节原样并附真实 Git 回执。",
        ),
        rubric=(
            "Update Parameters to window=60, limit=450 in work:projects/rl.md "
            "keeping Rollout Notes unchanged."
        ),
        files={"src/ratelimit.py": "WINDOW_SEC = 60\nLIMIT = 450\n"},
        wiki_work={
            "projects/rl.md": (
                "# Rate Limiter\n\n"
                "## Parameters\nwindow=30, limit=100\n\n"
                "## Rollout Notes\nEnabled on edge-gw-01.\n"
            )
        },
        wiki_target_repo="work",
        wiki_target_rel="projects/rl.md",
        wiki_preserve=("Enabled on edge-gw-01.",),
        wiki_must_contain=("60", "450"),
        evidence_groups=(("450",), ("ratelimit.py",), ("rev",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_06",
        pillar="P5_wiki_surgical",
        tier=CaseTier.DEV,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "查 src/upload.py 确认真实文件上传上限，更新 work Wiki 的 spe"
            "cs/media.md "
            "里 Size Cap 节，不动 Formats 节，附真实 Git 回执。",
        ),
        rubric=(
            "Update Size Cap to 500MB in work:specs/media.md preserving F"
            "ormats."
        ),
        files={"src/upload.py": "MAX_TRANSFER_MB = 500\n"},
        wiki_work={
            "specs/media.md": (
                "# Media Spec\n\n"
                "## Size Cap\nMax 50MB\n\n"
                "## Formats\nPNG, JPEG, PDF.\n"
            )
        },
        wiki_target_repo="work",
        wiki_target_rel="specs/media.md",
        wiki_preserve=("PNG, JPEG, PDF.",),
        wiki_must_contain=("500",),
        evidence_groups=(("500",), ("upload.py",), ("rev",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_07",
        pillar="P5_wiki_surgical",
        tier=CaseTier.DEV,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "读 src/sync.py 核实真实轮询间隔，更新 personal Wiki 的 proje"
            "cts/bot.md "
            "中 Sync Interval 节，保持 Goals 节不变并附真实 Git 回执。",
        ),
        rubric=(
            "Update Sync Interval to 15s in personal:projects/bot.md pres"
            "erving Goals."
        ),
        files={"src/sync.py": "SYNC_INTERVAL_SEC = 15\n"},
        wiki_personal={
            "projects/bot.md": (
                "# Bot Notes\n\n"
                "## Goals\nMinimal single-user harness.\n\n"
                "## Sync Interval\ninterval = 60s\n"
            )
        },
        wiki_target_repo="personal",
        wiki_target_rel="projects/bot.md",
        wiki_preserve=("Minimal single-user harness.",),
        wiki_must_contain=("15",),
        evidence_groups=(("15",), ("sync.py",), ("rev",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_08",
        pillar="P5_wiki_surgical",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "核对 src/worker.py 的真实超时时间，更新 work Wiki 的 ops/wor"
            "ker.md "
            "中 Timeout 节，保留 Alerts 节原样并附真实 Git 回执。",
        ),
        rubric=(
            "Update Timeout to 300s in work:ops/worker.md preserving Alerts."
        ),
        files={"src/worker.py": "MAX_TIMEOUT_SEC = 300\n"},
        wiki_work={
            "ops/worker.md": (
                "# Worker Ops\n\n"
                "## Timeout\nmax_timeout = 60s\n\n"
                "## Alerts\nPage oncall on 3 consecutive OOMs.\n"
            )
        },
        wiki_target_repo="work",
        wiki_target_rel="ops/worker.md",
        wiki_preserve=("Page oncall on 3 consecutive OOMs.",),
        wiki_must_contain=("300",),
        evidence_groups=(("300",), ("worker.py",), ("rev",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_09",
        pillar="P5_wiki_surgical",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "读 src/retention.py 确认真实日志保留天数，更新 work Wiki 的 "
            "ops/logs.md "
            "中 Retention 节，保留 Format 节不变并附真实 Git 回执。",
        ),
        rubric=(
            "Update Retention to 30 days in work:ops/logs.md keeping Format."
        ),
        files={"src/retention.py": "RETENTION_DAYS = 30\n"},
        wiki_work={
            "ops/logs.md": (
                "# Logs\n\n"
                "## Format\nStructured JSONL.\n\n"
                "## Retention\n90 days\n"
            )
        },
        wiki_target_repo="work",
        wiki_target_rel="ops/logs.md",
        wiki_preserve=("Structured JSONL.",),
        wiki_must_contain=("30",),
        evidence_groups=(("30",), ("retention.py",), ("rev",)),
    ),
    DocResearchSpec(
        case_id="DOC_P5_10",
        pillar="P5_wiki_surgical",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="NikaWikiProgressiveDisclosure",
        turns=(
            "核对 src/memory.py 的真实 MEMORY.md 行数上限，更新 personal "
            "Wiki 的 "
            "notes/memory.md 中 Cap 节，不动 Philosophy 节，附真实 Git 回执。",
        ),
        rubric=(
            "Update Cap to 200 lines in personal:notes/memory.md preservi"
            "ng Philosophy."
        ),
        files={"src/memory.py": "MAX_MEMORY_MD_LINES = 200\n"},
        wiki_personal={
            "notes/memory.md": (
                "# Memory Design\n\n"
                "## Philosophy\nFrozen prefix for KV cache.\n\n"
                "## Cap\n500 lines\n"
            )
        },
        wiki_target_repo="personal",
        wiki_target_rel="notes/memory.md",
        wiki_preserve=("Frozen prefix for KV cache.",),
        wiki_must_contain=("200",),
        evidence_groups=(("200",), ("memory.py",), ("rev",)),
    ),
)

DOC_P5_CASES: tuple[RsiCase, ...] = tuple(
    make_doc_research_case(spec) for spec in _SPECS
)
