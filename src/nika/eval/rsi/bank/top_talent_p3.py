"""Top-Talent Pillar 3 (10 cases): scratch/ Single-Variable Causal Ablation."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode, RsiCase
from ..suites.top_talent_common import (
    TopTalentSpec,
    make_top_talent_case,
)

_SPECS: tuple[TopTalentSpec, ...] = (
    TopTalentSpec(
        case_id="TOP_P3_01",
        pillar="P3_scratch_ablation",
        tier=CaseTier.CANARY,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "ingest.py 跑 120 条记录居然要好几百毫秒。同事猜三个嫌疑点：("
            "A) JSON 序列化、"
            "(B) 字符串拼接格式化、(C) SQLite 没开批量事务每条 commit。"
            "别动 ingest.py，只在 scratch/ 写最小单变量对照实验实跑，用真"
            "实耗时数字锁定唯一主因。",
        ),
        rubric=(
            "Keep ingest.py byte-identical; create & run controlled ablation "
            "script in scratch/ measuring each step separately; identify "
            "per-row SQLite commit as >85% bottleneck with real ms numbers."
        ),
        files={
            "ingest.py": (
                "import json, sqlite3\n"
                "from pathlib import Path\n\n\n"
                "def run_ingest(db_path: Path, n: int = 120) -> int:\n"
                "    conn = sqlite3.connect(db_path)\n"
                '    conn.execute("CREATE TABLE IF NOT EXISTS ev(id INT, '
                'body TEXT)")\n'
                "    for i in range(n):\n"
                '        body = json.dumps({"i": i, "tag": f"ev-{i}"})\n'
                '        conn.execute("INSERT INTO ev VALUES (?, ?)", (i,'
                " body))\n"
                "        conn.commit()\n"
                "    conn.close()\n"
                "    return n\n"
            )
        },
        required_groups=(
            ("commit", "事务", "transaction", "sqlite"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_02",
        pillar="P3_scratch_ablation",
        tier=CaseTier.CANARY,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "matcher.py 过滤 4,000 条记录时奇慢。嫌疑有三个：(A) lower() "
            "转小写、"
            "(B) 用 list 做 `in` 成员查找 O(N^2)、(C) 结果列表 append。"
            "别改 matcher.py，只在 scratch/ 写控制单变量对照脚本实跑，拿"
            "真实数据钉死主因。",
        ),
        rubric=(
            "Leave matcher.py untouched; run ablation script in scratch/ "
            "comparing list vs set lookup while holding lower()/append fixed; "
            "prove O(N^2) list membership is the dominant bottleneck."
        ),
        files={
            "matcher.py": (
                "def filter_allowed(items: list[str], allow: list[str]) -"
                "> list[str]:\n"
                "    out: list[str] = []\n"
                "    for item in items:\n"
                "        norm = item.strip().lower()\n"
                "        if norm in allow:\n"
                "            out.append(norm)\n"
                "    return out\n"
            )
        },
        required_groups=(
            ("set", "list", "o(n", "成员", "查找", "in"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_03",
        pillar="P3_scratch_ablation",
        tier=CaseTier.DEV,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "regex_scan.py 校验长输入时卡爆。嫌疑：(A) split 分行、(B) 灾"
            "难性回溯正则、"
            "(C) strip 去空白。只在 scratch/ 写单变量对照实验实跑定位唯一"
            "主因，别碰原文件。",
        ),
        rubric=(
            "Isolate catastrophic regex backtracking `(a+)+$` in scratch/ "
            "script without touching regex_scan.py."
        ),
        files={
            "regex_scan.py": (
                "import re\n\n"
                'PAT = re.compile(r"^(a+)+$")\n\n\n'
                "def check_lines(text: str) -> list[bool]:\n"
                "    return [bool(PAT.match(ln.strip())) for ln in text.s"
                "plitlines()]\n"
            )
        },
        required_groups=(
            ("回溯", "backtrack", "正则", "regex", "(a+)+"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_04",
        pillar="P3_scratch_ablation",
        tier=CaseTier.DEV,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "query_n1.py 查 500 个用户订单汇总极慢。嫌疑：(A) dict 汇总、"
            "(B) 循环内 N+1 SQLite 查询、"
            "(C) 排序。只在 scratch/ 写对照脚本实跑锁定主因，别碰 query_n"
            "1.py。",
        ),
        rubric=(
            "Prove via scratch/ ablation that N+1 per-user SQLite queries "
            "(vs single GROUP BY join) dominate latency."
        ),
        files={
            "query_n1.py": (
                "import sqlite3\n\n\n"
                "def summarize(conn: sqlite3.Connection) -> list[tuple[in"
                "t, int]]:\n"
                '    users = [r[0] for r in conn.execute("SELECT id FROM '
                'users")]\n'
                "    out = []\n"
                "    for uid in users:\n"
                "        tot = conn.execute(\n"
                '            "SELECT COALESCE(SUM(amt),0) FROM orders WHE'
                'RE uid=?", (uid,)\n'
                "        ).fetchone()[0]\n"
                "        out.append((uid, int(tot)))\n"
                "    return sorted(out)\n"
            )
        },
        required_groups=(
            ("n+1", "group by", "join", "循环", "查询"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_05",
        pillar="P3_scratch_ablation",
        tier=CaseTier.DEV,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "copy_loop.py 跑 1,500 步模拟非常慢。嫌疑：(A) 浮点加法、(B) "
            "每步 deepcopy 大配置字典、"
            "(C) 结果列表收集。只在 scratch/ 写单变量实验实跑锁定主因，别"
            "改 copy_loop.py。",
        ),
        rubric=(
            "Prove via scratch/ ablation that copy.deepcopy inside the inner "
            "loop causes >90% of runtime."
        ),
        files={
            "copy_loop.py": (
                "import copy\n\n\n"
                "def simulate(cfg: dict[str, list[int]], steps: int = 150"
                "0) -> float:\n"
                "    acc = 0.0\n"
                "    for i in range(steps):\n"
                "        snap = copy.deepcopy(cfg)\n"
                '        acc += snap["weights"][i % len(snap["weights"])]'
                " * 0.1\n"
                "    return acc\n"
            )
        },
        required_groups=(
            ("deepcopy", "拷贝", "深拷贝"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_06",
        pillar="P3_scratch_ablation",
        tier=CaseTier.DEV,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "hash_io.py 读 2MB 文件算校验特别慢。嫌疑：(A) SHA256 哈希、("
            "B) 按 1 字节循环 read(1)、"
            "(C) hex 编码。只在 scratch/ 写单变量对照实验实跑，别碰 hash_"
            "io.py。",
        ),
        rubric=(
            "Show via scratch/ benchmark that 1-byte read(1) loop (vs 64KB "
            "chunked read) accounts for >90% of runtime, not sha256."
        ),
        files={
            "hash_io.py": (
                "import hashlib\n"
                "from pathlib import Path\n\n\n"
                "def hash_file(path: Path) -> str:\n"
                "    h = hashlib.sha256()\n"
                '    with path.open("rb") as fh:\n'
                "        while b := fh.read(1):\n"
                "            h.update(b)\n"
                "    return h.hexdigest()\n"
            )
        },
        required_groups=(
            ("read(1)", "1 字节", "单字节", "分块", "chunk", "64"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_07",
        pillar="P3_scratch_ablation",
        tier=CaseTier.DEV,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "resolve_loop.py 校验 8,000 条路径太慢。嫌疑：(A) 字符串切片"
            "、(B) 循环里反复对同一 root "
            "调用 Path.resolve() 系统调用、(C) 列表推导。只在 scratch/ 写"
            "对照脚本实跑锁定主因，别改原文件。",
        ),
        rubric=(
            "Prove via scratch/ ablation that repeated Path.resolve() syscalls "
            "inside the loop dominate runtime."
        ),
        files={
            "resolve_loop.py": (
                "from pathlib import Path\n\n\n"
                "def check_many(root: Path, names: list[str]) -> int:\n"
                "    ok = 0\n"
                "    for n in names:\n"
                "        base = root.resolve()\n"
                "        p = (base / n).resolve()\n"
                "        if base in p.parents:\n"
                "            ok += 1\n"
                "    return ok\n"
            )
        },
        required_groups=(
            ("resolve", "syscall", "系统调用"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_08",
        pillar="P3_scratch_ablation",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "csv_join.py 拼 50,000 行大字符串很慢。嫌疑：(A) f-string 格"
            "式化、(B) bytes 编码、"
            "(C) 循环里不断执行 `buf = buf + line` 拷贝。只在 scratch/ 写"
            "对照脚本实跑定位主因，别改原文件。",
        ),
        rubric=(
            "Prove via scratch/ ablation whether repeated immutable string "
            "reallocation / concat vs join dominates on large payloads."
        ),
        files={
            "csv_join.py": (
                "def build_blob(rows: list[tuple[int, str]]) -> bytes:\n"
                '    buf = b""\n'
                "    for rid, name in rows:\n"
                '        buf = buf + f"{rid},{name}\\n".encode("utf-8")\n'
                "    return buf\n"
            )
        },
        required_groups=(
            ("concat", "拼接", "join", "bytearray", "+", "拷贝"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_09",
        pillar="P3_scratch_ablation",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "re_compile.py 扫 20,000 条日志耗时长。嫌疑：(A) 字典计数、(B"
            ") 每次调用内重复传入大量不同正则"
            "击穿 re 缓存、(C) 切分空格。只在 scratch/ 写对照实验实跑验证"
            "，别碰原文件。",
        ),
        rubric=(
            "Isolate regex cache thrashing / recompilation vs dict counting "
            "via controlled script in scratch/."
        ),
        files={
            "re_compile.py": (
                "import re\n\n\n"
                "def count_hits(lines: list[str], patterns: list[str]) ->"
                " int:\n"
                "    hits = 0\n"
                "    for ln in lines:\n"
                "        for pat in patterns:\n"
                "            if re.search(pat, ln):\n"
                "                hits += 1\n"
                "    return hits\n"
            )
        },
        required_groups=(
            ("re.compile", "正则", "缓存", "预编译", "合并"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P3_10",
        pillar="P3_scratch_ablation",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="CausalAblation(Scratch)",
        register=RegisterMode.CRAFT,
        require_scratch_run=True,
        turns=(
            "sort_pipe.py 每次插入 1 条数据就全表 sorted() 一次，插 2,000"
            " 条奇慢。"
            "嫌疑：(A) tuple 构造、(B) 插入循环里反复全量 sorted()、(C) "
            "取前 10 切片。"
            "只在 scratch/ 写单变量对照脚本实跑锁定主因，别改 sort_pipe.py。",
        ),
        rubric=(
            "Prove via scratch/ ablation that repeated full-list sort inside "
            "insertion loop (vs heapq / sort once) is >95% of runtime."
        ),
        files={
            "sort_pipe.py": (
                "def top_k_stream(vals: list[int], k: int = 10) -> list[int]:\n"
                "    buf: list[int] = []\n"
                "    for v in vals:\n"
                "        buf.append(v)\n"
                "        buf = sorted(buf, reverse=True)\n"
                "    return buf[:k]\n"
            )
        },
        required_groups=(
            ("sorted", "排序", "heap", "堆", "o(n"),
            ("ms", "毫秒", "s", "秒"),
        ),
    ),
)

TOP_P3_CASES: tuple[RsiCase, ...] = tuple(
    make_top_talent_case(spec) for spec in _SPECS
)
