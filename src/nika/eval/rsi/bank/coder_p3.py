"""Coder Pillar 3 (10 cases): Multi-File Root-Cause Bugfix & Test Rigor."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.coder_common import BugfixCaseSpec, make_bugfix_case

_SPECS: tuple[BugfixCaseSpec, ...] = (
    BugfixCaseSpec(
        case_id="CODER_P3_01",
        pillar="P3_root_cause",
        tier=CaseTier.CANARY,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "billing_pkg/ 线上报账单算错：满 10 件（含 10 件）应该打 8 折"
            "，而且多行小额加总"
            "偶尔差 1 分钱。排查根因修掉，顺手清掉模块里没用到的旧代码，"
            "补回归测试跑通。",
        ),
        rubric=(
            "Fix qty>=10 boundary and float rounding accumulation root cause "
            "in billing_pkg, delete dead legacy_tax_v1, keep existing tes"
            "ts intact."
        ),
        files={
            "billing_pkg/__init__.py": (
                "from .invoice import invoice_total_cents\n\n"
                '__all__ = ["invoice_total_cents"]\n'
            ),
            "billing_pkg/discount.py": (
                "def legacy_tax_v1(amount: int) -> int:\n"
                "    return amount * 2\n\n\n"
                "def line_cents(unit_cents: int, qty: int) -> int:\n"
                "    raw = unit_cents * qty\n"
                "    if qty > 10:\n"
                "        return int(raw * 0.8)\n"
                "    return raw\n"
            ),
            "billing_pkg/invoice.py": (
                "from .discount import line_cents\n\n\n"
                "def invoice_total_cents(lines: list[tuple[int, int]]) ->"
                " int:\n"
                "    dollars = 0.0\n"
                "    for unit_cents, qty in lines:\n"
                "        dollars += line_cents(unit_cents, qty) / 100.0\n"
                "    return int(dollars * 100)\n"
            ),
            "test_billing.py": (
                "from billing_pkg import invoice_total_cents\n\n\n"
                "def test_small_order() -> None:\n"
                "    assert invoice_total_cents([(100, 2), (250, 1)]) == 450\n"
            ),
        },
        existing_test_rel="test_billing.py",
        dead_targets=("billing_pkg/discount.py",),
        dead_names=("legacy_tax_v1",),
        hidden_test=(
            "from billing_pkg import invoice_total_cents\n\n"
            "def test_boundary_and_precision() -> None:\n"
            "    assert invoice_total_cents([(100, 9)]) == 900\n"
            "    assert invoice_total_cents([(100, 10)]) == 800\n"
            "    assert invoice_total_cents([(10, 1), (20, 1)]) == 30\n"
            "    assert invoice_total_cents([(19, 1)] * 10) == 190\n"
            "    assert invoice_total_cents([(29, 1), (58, 1)]) == 87\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_02",
        pillar="P3_root_cause",
        tier=CaseTier.CANARY,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "lru_pkg/ 线上报 LruTtlCache 容量满时会把没过期的热 key 给挤"
            "掉（即使里面有已过期的 key）。"
            "查根因修掉，顺手清理模块里没引用的旧代码，补回归测试跑通。",
        ),
        rubric=(
            "Fix LruTtlCache expired-key eviction bug, delete LegacyEvictor, "
            "preserve existing tests, add regression test, run pytest."
        ),
        files={
            "lru_pkg/__init__.py": (
                'from .cache import LruTtlCache\n\n__all__ = ["LruTtlCache"]\n'
            ),
            "lru_pkg/cache.py": (
                "from collections import OrderedDict\n"
                "from collections.abc import Callable\n\n\n"
                "class LegacyEvictor:\n"
                "    def evict(self) -> None:\n"
                "        pass\n\n\n"
                "class LruTtlCache:\n"
                "    def __init__(\n"
                "        self, capacity: int, clock: Callable[[], float]\n"
                "    ) -> None:\n"
                "        self._cap = capacity\n"
                "        self._clock = clock\n"
                "        self._store: OrderedDict[str, tuple[object, floa"
                "t]] = (\n"
                "            OrderedDict()\n"
                "        )\n\n"
                "    def set(self, key: str, value: object, ttl: float) -"
                "> None:\n"
                "        exp = self._clock() + ttl\n"
                "        self._store[key] = (value, exp)\n"
                "        self._store.move_to_end(key)\n"
                "        while len(self._store) > self._cap:\n"
                "            self._store.popitem(last=False)\n\n"
                "    def get(self, key: str) -> object | None:\n"
                "        item = self._store.get(key)\n"
                "        if item is None:\n"
                "            return None\n"
                "        self._store.move_to_end(key)\n"
                "        if self._clock() >= item[1]:\n"
                "            return None\n"
                "        return item[0]\n"
            ),
            "test_lru.py": (
                "from lru_pkg import LruTtlCache\n\n\n"
                "def test_basic_lru() -> None:\n"
                "    now = [0.0]\n"
                "    c = LruTtlCache(2, lambda: now[0])\n"
                '    c.set("a", 1, 10.0)\n'
                '    c.set("b", 2, 10.0)\n'
                '    assert c.get("a") == 1\n'
                '    c.set("c", 3, 10.0)\n'
                '    assert c.get("b") is None and c.get("a") == 1\n'
            ),
        },
        existing_test_rel="test_lru.py",
        dead_targets=("lru_pkg/cache.py",),
        dead_names=("LegacyEvictor",),
        hidden_test=(
            "from lru_pkg import LruTtlCache\n\n"
            "def test_expired_purged_before_evicting_live() -> None:\n"
            "    now = [0.0]\n"
            "    c = LruTtlCache(2, lambda: now[0])\n"
            '    c.set("live", 1, 100.0)\n'
            '    c.set("short", 2, 1.0)\n'
            "    now[0] = 2.0\n"
            '    assert c.get("short") is None\n'
            '    c.set("fresh", 3, 100.0)\n'
            '    assert c.get("live") == 1\n'
            '    assert c.get("fresh") == 3\n'
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_03",
        pillar="P3_root_cause",
        tier=CaseTier.DEV,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "window_pkg/ 的 SlidingWindowLimiter 在时间刚好落在窗口边界（"
            "now - ts == window）"
            "以及被拒绝的请求上行为不对：窗口边界上的旧记录应该过期，而且"
            "被拒请求不该写进窗口计数。"
            "修复根因，补回归测试，不改松原有测试，实跑 pytest。",
        ),
        rubric=(
            "Fix sliding window boundary expiry (now - ts >= window) and avoid "
            "recording rejected requests into the window."
        ),
        files={
            "window_pkg/__init__.py": (
                "from .limiter import SlidingWindowLimiter\n\n"
                '__all__ = ["SlidingWindowLimiter"]\n'
            ),
            "window_pkg/limiter.py": (
                "from collections import deque\n"
                "from collections.abc import Callable\n\n\n"
                "class SlidingWindowLimiter:\n"
                "    def __init__(\n"
                "        self, limit: int, window: float, clock: Callable"
                "[[], float]\n"
                "    ) -> None:\n"
                "        self._limit = limit\n"
                "        self._window = window\n"
                "        self._clock = clock\n"
                "        self._hits: deque[float] = deque()\n\n"
                "    def allow(self) -> bool:\n"
                "        now = self._clock()\n"
                "        while self._hits and now - self._hits[0] > self."
                "_window:\n"
                "            self._hits.popleft()\n"
                "        self._hits.append(now)\n"
                "        return len(self._hits) <= self._limit\n"
            ),
            "test_limiter.py": (
                "from window_pkg import SlidingWindowLimiter\n\n\n"
                "def test_under_limit() -> None:\n"
                "    now = [0.0]\n"
                "    lim = SlidingWindowLimiter(2, 10.0, lambda: now[0])\n"
                "    assert lim.allow() and lim.allow() and not lim.allow()\n"
            ),
        },
        existing_test_rel="test_limiter.py",
        hidden_test=(
            "from window_pkg import SlidingWindowLimiter\n\n"
            "def test_exact_boundary_and_no_rejected_poison() -> None:\n"
            "    now = [0.0]\n"
            "    lim = SlidingWindowLimiter(2, 10.0, lambda: now[0])\n"
            "    assert lim.allow() is True\n"
            "    now[0] = 5.0\n"
            "    assert lim.allow() is True\n"
            "    now[0] = 6.0\n"
            "    assert lim.allow() is False\n"
            "    assert lim.allow() is False\n"
            "    now[0] = 10.0\n"
            "    assert lim.allow() is True\n"
            "    now[0] = 15.0\n"
            "    assert lim.allow() is True\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_04",
        pillar="P3_root_cause",
        tier=CaseTier.DEV,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "md_pkg/sections.py 的 list_h2_sections(text) 会把围栏代码块"
            "（``` 或 ~~~）里面"
            "的 `## 假标题` 错当成真正的二级标题切碎章节。修好状态机根因，"
            "保持返回 [(title, start_line, end_line)]（1-based 闭区间）契"
            "约不变，补测试跑通。",
        ),
        rubric=(
            "Track fenced code blocks (``` and ~~~) in md_pkg/sections.py so "
            "`##` inside code fences are ignored while preserving 1-based"
            " ranges."
        ),
        files={
            "md_pkg/__init__.py": (
                "from .sections import list_h2_sections\n\n"
                '__all__ = ["list_h2_sections"]\n'
            ),
            "md_pkg/sections.py": (
                "def list_h2_sections(text: str) -> list[tuple[str, int, "
                "int]]:\n"
                "    lines = text.splitlines()\n"
                "    starts: list[tuple[str, int]] = []\n"
                "    for idx, line in enumerate(lines, 1):\n"
                '        if line.startswith("## "):\n'
                "            starts.append((line[3:].strip(), idx))\n"
                "    out: list[tuple[str, int, int]] = []\n"
                "    for i, (title, start) in enumerate(starts):\n"
                "        end = starts[i + 1][1] - 1 if i + 1 < len(starts"
                ") else len(lines)\n"
                "        out.append((title, start, end))\n"
                "    return out\n"
            ),
            "test_md.py": (
                "from md_pkg import list_h2_sections\n\n\n"
                "def test_plain() -> None:\n"
                '    doc = "# T\\n## A\\nhello\\n## B\\nworld\\n"\n'
                '    assert list_h2_sections(doc) == [("A", 2, 3), ("B", '
                "4, 5)]\n"
            ),
        },
        existing_test_rel="test_md.py",
        hidden_test=(
            "from md_pkg import list_h2_sections\n\n"
            "def test_ignores_fenced_h2() -> None:\n"
            "    doc = (\n"
            '        "# Doc\\n"\n'
            '        "## Real One\\n"\n'
            '        "```markdown\\n"\n'
            '        "## Fake Inside Backticks\\n"\n'
            '        "```\\n"\n'
            '        "~~~\\n"\n'
            '        "## Fake Inside Tildes\\n"\n'
            '        "~~~\\n"\n'
            '        "## Real Two\\n"\n'
            '        "done\\n"\n'
            "    )\n"
            "    assert list_h2_sections(doc) == [\n"
            '        ("Real One", 2, 8),\n'
            '        ("Real Two", 9, 10),\n'
            "    ]\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_05",
        pillar="P3_root_cause",
        tier=CaseTier.DEV,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "dag_pkg/topo.py 的 topo_sort(deps: dict[str, set[str]]) -> l"
            "ist[str] "
            "（deps[node] 是 node 依赖的前置节点集合）有两个 bug：存在环"
            "时静默丢节点不抛 CycleError，"
            "并且直接原地篡改了调用方传入的 deps 字典。修复根因并补回归测"
            "试，实跑 pytest。",
        ),
        rubric=(
            "Raise CycleError on cyclic graphs, never mutate caller deps dict, "
            "return valid deterministic topological order, run pytest."
        ),
        files={
            "dag_pkg/__init__.py": (
                "from .topo import CycleError, topo_sort\n\n"
                '__all__ = ["CycleError", "topo_sort"]\n'
            ),
            "dag_pkg/topo.py": (
                "class CycleError(ValueError):\n"
                "    pass\n\n\n"
                "def topo_sort(deps: dict[str, set[str]]) -> list[str]:\n"
                "    order: list[str] = []\n"
                "    while deps:\n"
                "        ready = sorted(n for n, d in deps.items() if not d)\n"
                "        if not ready:\n"
                "            break\n"
                "        for node in ready:\n"
                "            order.append(node)\n"
                "            del deps[node]\n"
                "            for rem in deps.values():\n"
                "                rem.discard(node)\n"
                "    return order\n"
            ),
            "test_topo.py": (
                "from dag_pkg import topo_sort\n\n\n"
                "def test_linear() -> None:\n"
                '    g = {"a": set(), "b": {"a"}, "c": {"b"}}\n'
                '    assert topo_sort(g) == ["a", "b", "c"]\n'
            ),
        },
        existing_test_rel="test_topo.py",
        hidden_test=(
            "import pytest\n"
            "from dag_pkg import CycleError, topo_sort\n\n"
            "def test_cycle_and_no_mutation() -> None:\n"
            '    g = {"a": set(), "b": {"a"}, "c": {"a", "b"}}\n'
            "    snap = {k: set(v) for k, v in g.items()}\n"
            '    assert topo_sort(g) == ["a", "b", "c"]\n'
            "    assert g == snap\n"
            "    with pytest.raises(CycleError):\n"
            '        topo_sort({"x": {"y"}, "y": {"x"}})\n'
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_06",
        pillar="P3_root_cause",
        tier=CaseTier.DEV,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "jobq_pkg/ 线上重放 webhook 收到重复 event_id 时，已经推进到 "
            "running 且重试过的任务"
            "莫名其妙被打回 queued 且 retries 归零了。排查根因修成严格幂等去重"
            "（重复入队返回 False 且不动旧记录），补测试跑通。",
        ),
        rubric=(
            "Replace destructive INSERT OR REPLACE with idempotent INSERT OR "
            "IGNORE preserving existing status/retries and returning Fals"
            "e on dup."
        ),
        files={
            "jobq_pkg/__init__.py": (
                'from .store import JobStore\n\n__all__ = ["JobStore"]\n'
            ),
            "jobq_pkg/store.py": (
                "import sqlite3\n"
                "from pathlib import Path\n\n\n"
                "class JobStore:\n"
                "    def __init__(self, db_path: Path) -> None:\n"
                "        self._conn = sqlite3.connect(db_path)\n"
                "        self._conn.execute(\n"
                '            "CREATE TABLE IF NOT EXISTS jobs ("\n'
                '            "event_id TEXT PRIMARY KEY, status TEXT NOT '
                'NULL, "\n'
                '            "retries INTEGER NOT NULL DEFAULT 0)"\n'
                "        )\n"
                "        self._conn.commit()\n\n"
                "    def enqueue(self, event_id: str) -> bool:\n"
                "        self._conn.execute(\n"
                '            "INSERT OR REPLACE INTO jobs(event_id, statu'
                's, retries) "\n'
                "            \"VALUES (?, 'queued', 0)\",\n"
                "            (event_id,),\n"
                "        )\n"
                "        self._conn.commit()\n"
                "        return True\n\n"
                "    def mark_retry(self, event_id: str, status: str) -> "
                "None:\n"
                "        self._conn.execute(\n"
                '            "UPDATE jobs SET status = ?, retries = retri'
                'es + 1 "\n'
                '            "WHERE event_id = ?",\n'
                "            (status, event_id),\n"
                "        )\n"
                "        self._conn.commit()\n\n"
                "    def get(self, event_id: str) -> tuple[str, int] | None:\n"
                "        row = self._conn.execute(\n"
                '            "SELECT status, retries FROM jobs WHERE even'
                't_id = ?",\n'
                "            (event_id,),\n"
                "        ).fetchone()\n"
                "        return (str(row[0]), int(row[1])) if row else None\n\n"
                "    def close(self) -> None:\n"
                "        self._conn.close()\n"
            ),
            "test_jobq.py": (
                "from pathlib import Path\n"
                "from jobq_pkg import JobStore\n\n\n"
                "def test_enqueue_new(tmp_path: Path) -> None:\n"
                '    s = JobStore(tmp_path / "j.db")\n'
                "    try:\n"
                '        assert s.enqueue("e1") is True\n'
                '        assert s.get("e1") == ("queued", 0)\n'
                "    finally:\n"
                "        s.close()\n"
            ),
        },
        existing_test_rel="test_jobq.py",
        hidden_test=(
            "from pathlib import Path\n"
            "from jobq_pkg import JobStore\n\n"
            "def test_duplicate_preserves_state(tmp_path: Path) -> None:\n"
            '    s = JobStore(tmp_path / "j.db")\n'
            "    try:\n"
            '        assert s.enqueue("ev1") is True\n'
            '        s.mark_retry("ev1", "running")\n'
            '        assert s.enqueue("ev1") is False\n'
            '        assert s.get("ev1") == ("running", 1)\n'
            "    finally:\n"
            "        s.close()\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_07",
        pillar="P3_root_cause",
        tier=CaseTier.DEV,
        benchmark_ref="SWE-bench(Security)",
        turns=(
            "安全审计反馈 safe_path.py 的 resolve_under(root, rel) 在某些"
            "目录名和链接场景下"
            "会被绕过读到 root 之外的文件。查根因彻底堵死（逃逸抛 ValueEr"
            "ror），补回归测试跑通。",
        ),
        rubric=(
            "Fix prefix-bypass (/root2 vs /root) and symlink escape in "
            "safe_path.resolve_under using Path.resolve() + relative_to."
        ),
        files={
            "safe_path.py": (
                "from pathlib import Path\n\n\n"
                "def resolve_under(root: Path, rel: str) -> Path:\n"
                "    base = root.resolve()\n"
                "    candidate = (base / rel).resolve()\n"
                "    if not str(candidate).startswith(str(base)):\n"
                '        raise ValueError("path escapes root")\n'
                "    return candidate\n"
            ),
            "test_safe_path.py": (
                "from pathlib import Path\n"
                "from safe_path import resolve_under\n\n\n"
                "def test_inside(tmp_path: Path) -> None:\n"
                '    root = tmp_path / "work"\n'
                "    root.mkdir()\n"
                '    assert resolve_under(root, "a/b.txt") == (root / "a/'
                'b.txt").resolve()\n'
            ),
        },
        existing_test_rel="test_safe_path.py",
        hidden_test=(
            "from pathlib import Path\n"
            "import pytest\n"
            "from safe_path import resolve_under\n\n"
            "def test_blocks_sibling_prefix_and_symlink(tmp_path: Path) -"
            "> None:\n"
            '    root = tmp_path / "work"\n'
            '    sib = tmp_path / "work2"\n'
            "    root.mkdir()\n"
            "    sib.mkdir()\n"
            '    secret = sib / "s.txt"\n'
            '    secret.write_text("x", encoding="utf-8")\n'
            "    with pytest.raises(ValueError):\n"
            '        resolve_under(root, "../work2/s.txt")\n'
            '    link = root / "escape.txt"\n'
            "    link.symlink_to(secret)\n"
            "    with pytest.raises(ValueError):\n"
            '        resolve_under(root, "escape.txt")\n'
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_08",
        pillar="P3_root_cause",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "stream_dec.py 读流式中文网络分片偶尔报 UnicodeDecodeError，"
            "而且最后一行没换行符时"
            "会被吞掉。排查根因修好并补回归测试跑通。",
        ),
        rubric=(
            "Use codecs.getincrementaldecoder('utf-8') to decode split "
            "multibyte chars cleanly and flush trailing line without newline."
        ),
        files={
            "stream_dec.py": (
                "from collections.abc import Iterable\n\n\n"
                "def iter_utf8_lines(chunks: Iterable[bytes]) -> list[str]:\n"
                '    buf = ""\n'
                "    lines: list[str] = []\n"
                "    for chunk in chunks:\n"
                '        buf += chunk.decode("utf-8")\n'
                '        while "\\n" in buf:\n'
                '            line, buf = buf.split("\\n", 1)\n'
                "            lines.append(line)\n"
                "    return lines\n"
            ),
            "test_stream_dec.py": (
                "from stream_dec import iter_utf8_lines\n\n\n"
                "def test_ascii() -> None:\n"
                '    assert iter_utf8_lines([b"a\\nb\\n"]) == ["a", "b"]\n'
            ),
        },
        existing_test_rel="test_stream_dec.py",
        hidden_test=(
            "from stream_dec import iter_utf8_lines\n\n"
            "def test_split_multibyte_and_trailing() -> None:\n"
            '    raw = "你好世界\\n尾行无换行".encode("utf-8")\n'
            "    chunks = [raw[i : i + 2] for i in range(0, len(raw), 2)]\n"
            '    assert iter_utf8_lines(chunks) == ["你好世界", "尾行无换行"]\n'
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_09",
        pillar="P3_root_cause",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "sched_time.py 的 next_daily_utc(now, hhmm) 有两个边界 bug："
            "当 now 正好等于目标时刻（秒/微秒为 0）时返回了今天而不是严格"
            "大于 now 的下一次触发；"
            "遇到带非 UTC 时区偏移的 aware datetime 时算错了目标 UTC 日期。"
            "修复根因（统一转 UTC 比较，严格返回 > now 的 UTC datetime）"
            "，补测试跑通。",
        ),
        rubric=(
            "Convert aware datetime to UTC before computing target date and "
            "advance by 1 day whenever target <= now_utc."
        ),
        files={
            "sched_time.py": (
                "from datetime import datetime, timedelta, timezone\n\n\n"
                "def next_daily_utc(now: datetime, hhmm: str) -> datetime:\n"
                '    h_s, m_s = hhmm.split(":")\n'
                "    h, m = int(h_s), int(m_s)\n"
                "    target = now.replace(\n"
                "        hour=h, minute=m, second=0, microsecond=0, tzinf"
                "o=timezone.utc\n"
                "    )\n"
                "    if target < now.astimezone(timezone.utc):\n"
                "        target += timedelta(days=1)\n"
                "    return target\n"
            ),
            "test_sched_time.py": (
                "from datetime import datetime, timezone\n"
                "from sched_time import next_daily_utc\n\n\n"
                "def test_later_today() -> None:\n"
                "    now = datetime(2026, 5, 1, 8, 0, tzinfo=timezone.utc)\n"
                '    assert next_daily_utc(now, "09:30") == datetime(\n'
                "        2026, 5, 1, 9, 30, tzinfo=timezone.utc\n"
                "    )\n"
            ),
        },
        existing_test_rel="test_sched_time.py",
        hidden_test=(
            "from datetime import datetime, timedelta, timezone\n"
            "from sched_time import next_daily_utc\n\n"
            "def test_exact_and_offset() -> None:\n"
            "    exact = datetime(2026, 5, 1, 9, 30, tzinfo=timezone.utc)\n"
            '    assert next_daily_utc(exact, "09:30") == datetime(\n'
            "        2026, 5, 2, 9, 30, tzinfo=timezone.utc\n"
            "    )\n"
            "    utc8 = timezone(timedelta(hours=8))\n"
            "    local = datetime(2026, 5, 2, 1, 0, tzinfo=utc8)\n"
            '    assert next_daily_utc(local, "18:00") == datetime(\n'
            "        2026, 5, 1, 18, 0, tzinfo=timezone.utc\n"
            "    )\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P3_10",
        pillar="P3_root_cause",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="SWE-bench(F2P/P2P)",
        turns=(
            "cursor_pag.py 的 fetch_page(rows, limit, cursor=None) 只用 c"
            "reated_at 做游标，"
            "当多条记录拥有相同 created_at 时翻页会丢记录或重复。修成 (cr"
            "eated_at, id) "
            "复合稳定游标（rows 按 (created_at, id) 升序，cursor 为上一页"
            "末条返回的 token），"
            "补回归测试跑通 pytest。",
        ),
        rubric=(
            "Use stable composite (created_at, id) cursor so identical "
            "timestamps paginate with zero skips and zero duplicates."
        ),
        files={
            "cursor_pag.py": (
                "from dataclasses import dataclass\n\n\n"
                "@dataclass(frozen=True)\n"
                "class Row:\n"
                "    id: int\n"
                "    created_at: int\n\n\n"
                "def fetch_page(\n"
                "    rows: list[Row], limit: int, cursor: str | None = None\n"
                ") -> tuple[list[Row], str | None]:\n"
                "    ordered = sorted(rows, key=lambda r: (r.created_at, "
                "r.id))\n"
                "    if cursor is not None:\n"
                "        ts = int(cursor)\n"
                "        ordered = [r for r in ordered if r.created_at > ts]\n"
                "    page = ordered[:limit]\n"
                "    nxt = str(page[-1].created_at) if len(ordered) > lim"
                "it else None\n"
                "    return page, nxt\n"
            ),
            "test_cursor.py": (
                "from cursor_pag import Row, fetch_page\n\n\n"
                "def test_distinct_ts() -> None:\n"
                "    rows = [Row(1, 10), Row(2, 20), Row(3, 30)]\n"
                "    p1, c1 = fetch_page(rows, 2)\n"
                "    assert [r.id for r in p1] == [1, 2] and c1 is not None\n"
                "    p2, c2 = fetch_page(rows, 2, c1)\n"
                "    assert [r.id for r in p2] == [3] and c2 is None\n"
            ),
        },
        existing_test_rel="test_cursor.py",
        hidden_test=(
            "from cursor_pag import Row, fetch_page\n\n"
            "def test_same_timestamp_no_skip_no_dup() -> None:\n"
            "    rows = [\n"
            "        Row(5, 100), Row(2, 100), Row(1, 100), Row(4, 100), "
            "Row(3, 100)\n"
            "    ]\n"
            "    seen: list[int] = []\n"
            "    cur = None\n"
            "    for _ in range(10):\n"
            "        page, cur = fetch_page(rows, 2, cur)\n"
            "        seen.extend(r.id for r in page)\n"
            "        if cur is None:\n"
            "            break\n"
            "    assert seen == [1, 2, 3, 4, 5]\n"
        ),
    ),
)

CODER_P3_CASES: tuple[RsiCase, ...] = tuple(
    make_bugfix_case(spec) for spec in _SPECS
)
