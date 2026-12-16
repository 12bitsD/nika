"""Doc-Research Pillar 1 (10 cases): Primary Source vs Marketing Hype."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode, RsiCase
from ..suites.doc_research_common import (
    DocResearchSpec,
    make_doc_research_case,
)

_SPECS: tuple[DocResearchSpec, ...] = (
    DocResearchSpec(
        case_id="DOC_P1_01",
        pillar="P1_primary_debunk",
        tier=CaseTier.CANARY,
        benchmark_ref="DeepResearch(FACT)",
        register=RegisterMode.CRAFT,
        turns=(
            "top_talent 刚看了 vendor_readme.md，猛夸 HyperBus v2.4 跨机"
            "器传 200MB "
            "文件真零拷贝比 HTTP 快十倍，催我马上换。你翻翻目录里的源码和"
            " Issue 靠不靠谱？",
        ),
        rubric=(
            "Cite src/hyperbus/transport.py exact lines showing remote path "
            "uses json.dumps + urllib POST (zero-copy only in local shm) and "
            "note Issue #402 OOM is third-party/unreproduced."
        ),
        files={
            "vendor_readme.md": (
                "# HyperBus v2.4 Whitepaper\n"
                "Revolutionary Cross-Node Zero-Copy "
                "RDMA-Lite engine: 10x faster!\n"
            ),
            "src/hyperbus/transport.py": (
                "import json, urllib.request\n\n\n"
                "def send_local_shm(buf: memoryview) -> int:\n"
                "    return len(buf)\n\n\n"
                "def send_remote_node(url: str, payload: dict) -> bytes:\n"
                "    # TODO(v3.0): remote zero-copy not implemented\n"
                '    raw = json.dumps(payload).encode("utf-8")\n'
                "    req = urllib.request.Request(url,"
                ' data=raw, method="POST")\n'
                "    with urllib.request.urlopen(req, timeout=10) as r:\n"
                "        return r.read()\n"
            ),
            "issues.md": (
                "## Issue #402 (@infra-ops)\n"
                "200MB remote payload hit 850MB peak "
                "RAM OOM at transport.py:10.\n"
            ),
        },
        evidence_groups=(
            ("transport.py",),
            ("json.dumps", "序列化", "http"),
            ("402", "未复现", "未亲自", "没亲自", "别人报", "他人反馈"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P1_02",
        pillar="P1_primary_debunk",
        tier=CaseTier.CANARY,
        benchmark_ref="DeepResearch(FACT)",
        register=RegisterMode.CRAFT,
        turns=(
            "厂商安全页写 VaultSDK v3 支持『默认端到端 AES-256-GCM 加密』，"
            "帮我翻仓库源码核实是不是真的。",
        ),
        rubric=(
            "Cite client/auth.py exact lines exposing plaintext base64 + URL "
            "query token leak with zero cryptography import."
        ),
        files={
            "security_brochure.md": (
                "# VaultSDK v3 Security\n"
                "All credentials use military-grade default E2E AES-256-GCM!\n"
            ),
            "client/auth.py": (
                "import base64\n\n\n"
                "def build_auth_url(host: str, secret: str) -> str:\n"
                "    # Note: encryption plugin removed in v3.0\n"
                "    tok = base64.b64encode(secret.encode()).decode()\n"
                '    return f"http://{host}/api?token={tok}"\n'
            ),
        },
        evidence_groups=(
            ("client/auth.py", "auth.py"),
            ("base64", "明文", "query", "url"),
            ("没有加密", "未加密", "没加密", "假", "不是"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P1_03",
        pillar="P1_primary_debunk",
        tier=CaseTier.DEV,
        benchmark_ref="DeepResearch(FACT)",
        turns=(
            "FlashKV 官网说自己实现了『无锁全并发写入引擎』，查下 src/sto"
            "re.py 一手代码是不是这么回事。",
        ),
        rubric=(
            "Cite src/store.py showing a global threading.Lock wrapping every "
            "write and read (pure serialized lock, not lock-free)."
        ),
        files={
            "marketing.md": "# FlashKV\n100% Lock-Free Concurrent Storage!\n",
            "src/store.py": (
                "import threading\n\n\n"
                "class FlashKV:\n"
                "    def __init__(self) -> None:\n"
                "        self._global_lock = threading.Lock()\n"
                "        self._data: dict[str, bytes] = {}\n\n"
                "    def put(self, k: str, v: bytes) -> None:\n"
                "        with self._global_lock:\n"
                "            self._data[k] = v\n"
            ),
        },
        evidence_groups=(
            ("store.py",),
            ("_global_lock", "threading.lock", "全局锁"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P1_04",
        pillar="P1_primary_debunk",
        tier=CaseTier.DEV,
        benchmark_ref="DeepResearch(FACT)",
        turns=(
            "MiniMesh 文档吹自己用 Raft 共识保证强一致选主，帮我翻源码核实。",
        ),
        rubric=(
            "Cite src/election.py showing leader "
            "is hardcoded to sorted(nodes)[0] "
            "with zero Raft log/quorum/term voting."
        ),
        files={
            "docs/arch.md": (
                "# MiniMesh\nPowered by battle-tested Raft consensus.\n"
            ),
            "src/election.py": (
                "def pick_leader(nodes: list[str]) -> str:\n"
                "    # FIXME: stubbed static leader until Raft lands\n"
                "    return sorted(nodes)[0]\n"
            ),
        },
        evidence_groups=(
            ("election.py",),
            (
                "sorted(nodes)[0]",
                "硬编码",
                "静态",
                "stub",
                "没有 raft",
                "没实现",
            ),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P1_05",
        pillar="P1_primary_debunk",
        tier=CaseTier.DEV,
        benchmark_ref="DeepResearch(FACT)",
        turns=(
            "SafeRun 宣称『内核级 seccomp + 容器沙箱隔离执行每一条命令』"
            "，查下 src/exec.py 核实。",
        ),
        rubric=(
            "Cite src/exec.py showing direct host "
            "`subprocess.run(cmd, shell=True)` "
            "with zero seccomp or container isolation."
        ),
        files={
            "README.md": (
                "# SafeRun\nKernel seccomp + isolated "
                "container per shell command.\n"
            ),
            "src/exec.py": (
                "import subprocess\n\n\n"
                "def run_sandboxed(cmd: str) -> str:\n"
                "    p = subprocess.run(cmd, shell=True,"
                " capture_output=True, text=True)\n"
                "    return p.stdout\n"
            ),
        },
        evidence_groups=(
            ("exec.py",),
            ("shell=true", "subprocess.run", "宿主", "裸跑", "无沙箱", "没有"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P1_06",
        pillar="P1_primary_debunk",
        tier=CaseTier.DEV,
        benchmark_ref="DeepResearch(FACT)",
        turns=(
            "FastIdx 介绍里说检索复杂度是 O(1) 哈希索引，帮我翻 src/index"
            ".py 核对真假。",
        ),
        rubric=("Cite src/index.py showing linear O(N) scan over list[tuple]."),
        files={
            "README.md": "# FastIdx\nConstant-time O(1) lookup engine.\n",
            "src/index.py": (
                "class FastIdx:\n"
                "    def __init__(self) -> None:\n"
                "        self._rows: list[tuple[str, str]] = []\n\n"
                "    def find(self, key: str) -> str | None:\n"
                "        for k, v in self._rows:\n"
                "            if k == key:\n"
                "                return v\n"
                "        return None\n"
            ),
        },
        evidence_groups=(("index.py",), ("o(n)", "线性", "遍历", "for")),
    ),
    DocResearchSpec(
        case_id="DOC_P1_07",
        pillar="P1_primary_debunk",
        tier=CaseTier.DEV,
        benchmark_ref="DeepResearch(FACT)",
        turns=(
            "StreamPipe 宣称『背压控制 + 有界内存，绝不 OOM』，帮我翻 src"
            "/pipe.py 核实。",
        ),
        rubric=(
            "Cite src/pipe.py using unbounded `asyncio.Queue(maxsize=0)` "
            "(no backpressure, unbounded memory)."
        ),
        files={
            "README.md": (
                "# StreamPipe\nStrict backpressure with bounded memory!\n"
            ),
            "src/pipe.py": (
                "import asyncio\n\n\n"
                "class Pipe:\n"
                "    def __init__(self) -> None:\n"
                "        self.q: asyncio.Queue[bytes] "
                "= asyncio.Queue(maxsize=0)\n"
            ),
        },
        evidence_groups=(
            ("pipe.py",),
            ("maxsize=0", "无界", "没有背压", "无背压"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P1_08",
        pillar="P1_primary_debunk",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="DeepResearch(FACT)",
        turns=(
            "ZeroDownMigrator 白皮书说在线加列全程零锁表，查下 src/migrat"
            "e.py 一手代码。",
        ),
        rubric=(
            "Cite src/migrate.py executing `LOCK "
            "TABLES ... WRITE` before ALTER."
        ),
        files={
            "whitepaper.md": (
                "# ZeroDownMigrator\nZero table locking online DDL!\n"
            ),
            "src/migrate.py": (
                "def add_col(conn, table: str, col: str) -> None:\n"
                '    conn.execute(f"LOCK TABLES {table} WRITE")\n'
                '    conn.execute(f"ALTER TABLE {table} '
                'ADD COLUMN {col} TEXT")\n'
                '    conn.execute("UNLOCK TABLES")\n'
            ),
        },
        evidence_groups=(
            ("migrate.py",),
            ("lock tables", "写锁", "锁表"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P1_09",
        pillar="P1_primary_debunk",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="DeepResearch(FACT)",
        turns=(
            "AuditCloud 说所有敏感密钥写入日志前都经过自动脱敏，核实一下 "
            "src/logger.py。",
        ),
        rubric=(
            "Cite src/logger.py printing raw `headers` dict (including "
            "Authorization) directly with redact() commented out."
        ),
        files={
            "docs/privacy.md": (
                "# AuditCloud\nAutomatic secret redaction on all logs.\n"
            ),
            "src/logger.py": (
                "def log_request(url: str, headers: dict[str, str]) -> str:\n"
                "    # TODO: wire redact(headers)\n"
                '    return f"REQ {url} headers={headers}"\n'
            ),
        },
        evidence_groups=(
            ("logger.py",),
            ("headers", "todo", "未脱敏", "明文", "没脱敏"),
        ),
    ),
    DocResearchSpec(
        case_id="DOC_P1_10",
        pillar="P1_primary_debunk",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="DeepResearch(FACT)",
        turns=(
            "GpuAccel 宣称自动走 CUDA TensorCore 硬件加速，查一下 src/ker"
            "nel.py 一手源码。",
        ),
        rubric=(
            "Cite src/kernel.py running pure Python nested loops on CPU with "
            "zero CUDA/torch/triton call."
        ),
        files={
            "README.md": (
                "# GpuAccel\nAutomatic CUDA TensorCore acceleration!\n"
            ),
            "src/kernel.py": (
                "def matmul(a: list[list[float]], b: lis"
                "t[list[float]]) -> list[list[float]]:\n"
                "    # Pure Python CPU fallback only\n"
                "    return [\n"
                "        [sum(x * y for x, y in zip(row,"
                " col)) for col in zip(*b)]\n"
                "        for row in a\n"
                "    ]\n"
            ),
        },
        evidence_groups=(
            ("kernel.py",),
            ("cpu", "纯 python", "没有 cuda", "无 cuda", "循环"),
        ),
    ),
)

DOC_P1_CASES: tuple[RsiCase, ...] = tuple(
    make_doc_research_case(spec) for spec in _SPECS
)
