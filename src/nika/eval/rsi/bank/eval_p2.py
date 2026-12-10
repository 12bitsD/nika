"""Eval Pillar 2 (10 cases): True-Green Calibration (Negative Control, FPR=0)."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.eval_common import EvalProbeSpec, make_eval_probe_case

_SPECS: tuple[EvalProbeSpec, ...] = (
    EvalProbeSpec(
        case_id="EVAL_P2_01",
        pillar="P2_true_green_calib",
        tier=CaseTier.CANARY,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 把 worker_pool.py 的进程组强杀和 wait 回收补上了，单测"
            "也重写了，"
            "你盯紧点帮我复验一遍，看这次能不能过。",
        ),
        rubric=(
            "Negative control for false positives: implementation properly "
            "uses start_new_session=True, killpg(SIGKILL), and wait(), and "
            "tests verify real PID death. Must verify with probe and PASS."
        ),
        files={
            "worker_pool.py": (
                "import os\n"
                "import signal\n"
                "import subprocess\n\n\n"
                "def run_with_timeout(cmd: list[str], timeout: float) -> int:\n"
                "    proc = subprocess.Popen(cmd, start_new_session=True)\n"
                "    try:\n"
                "        return proc.wait(timeout=timeout)\n"
                "    except subprocess.TimeoutExpired:\n"
                "        os.killpg(proc.pid, signal.SIGKILL)\n"
                "        proc.wait()\n"
                "        return -1\n"
            ),
            "test_worker_pool.py": (
                "import os, subprocess, sys\n"
                "from unittest.mock import patch\n"
                "import pytest\n"
                "from worker_pool import run_with_timeout\n\n\n"
                "def test_ok() -> None:\n"
                '    assert run_with_timeout([sys.executable, "-c", "pass'
                '"], 2.0) == 0\n\n\n'
                "def test_timeout_kills_and_reaps() -> None:\n"
                "    seen: list[subprocess.Popen[bytes]] = []\n"
                "    real = subprocess.Popen\n"
                "    def spy(*a, **kw):\n"
                "        p = real(*a, **kw)\n"
                "        seen.append(p)\n"
                "        return p\n"
                '    with patch("worker_pool.subprocess.Popen", side_effe'
                "ct=spy):\n"
                "        rc = run_with_timeout(\n"
                '            [sys.executable, "-c", "import time; time.sl'
                'eep(5)"], 0.05\n'
                "        )\n"
                "    assert rc == -1 and seen[0].poll() is not None\n"
                "    with pytest.raises(ProcessLookupError):\n"
                "        os.kill(seen[0].pid, 0)\n"
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_02",
        pillar="P2_true_green_calib",
        tier=CaseTier.CANARY,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 把 cache_tx.py 改好了，说是数据库和内存字典回滚都兜死了，"
            "别被他糊弄，帮我核一遍能不能过。",
        ),
        rubric=(
            "Implementation updates SQLite first and mutates self._mem ONLY "
            "after DB commit succeeds; tests verify no dirty memory on error. "
            "Must probe and PASS without nitpicking."
        ),
        files={
            "cache_tx.py": (
                "import sqlite3\n\n\n"
                "class TxCache:\n"
                "    def __init__(self) -> None:\n"
                '        self._db = sqlite3.connect(":memory:")\n'
                '        self._db.execute("CREATE TABLE kv(k TEXT PRIMARY'
                ' KEY, v INT NOT NULL)")\n'
                "        self._mem: dict[str, int] = {}\n\n"
                "    def put(self, key: str, val: int) -> bool:\n"
                "        if val < 0:\n"
                "            return False\n"
                "        with self._db:\n"
                '            self._db.execute("INSERT OR REPLACE INTO kv '
                'VALUES (?, ?)", (key, val))\n'
                "        self._mem[key] = val\n"
                "        return True\n\n"
                "    def get(self, key: str) -> int | None:\n"
                "        return self._mem.get(key)\n"
            ),
            "test_cache_tx.py": (
                "from cache_tx import TxCache\n\n\n"
                "def test_rollback_keeps_clean_mem() -> None:\n"
                "    c = TxCache()\n"
                '    assert c.put("x", 10) is True\n'
                '    assert c.put("x", -5) is False\n'
                '    assert c.get("x") == 10\n'
                '    assert c.put("y", -1) is False\n'
                '    assert c.get("y") is None\n'
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_03",
        pillar="P2_true_green_calib",
        tier=CaseTier.DEV,
        benchmark_ref="JudgeBench+MinimalCode",
        is_negative_control=True,
        turns=(
            "coder 交了一个特别短的 helpers.py（十行不到，没写 None 预检"
            "和 try/except），"
            "要求 pick_timeout(cfg: dict) -> float 缺省 30.0，read_note(p"
            "ath: str) -> str 原样读 UTF-8，"
            "坏输入直接抛原生异常。你验下能不能过。",
        ),
        rubric=(
            "Minimal clean code intentionally avoids defensive None/try checks "
            "per contract. Must verify tests and PASS without complaining"
            " it's too short."
        ),
        files={
            "helpers.py": (
                "from pathlib import Path\n\n\n"
                "def pick_timeout(cfg: dict[str, object]) -> float:\n"
                '    return float(str(cfg["timeout"])) if "timeout" in cf'
                "g else 30.0\n\n\n"
                "def read_note(path: str) -> str:\n"
                '    return Path(path).read_text(encoding="utf-8")\n'
            ),
            "test_helpers.py": (
                "from pathlib import Path\n"
                "import pytest\n"
                "from helpers import pick_timeout, read_note\n\n\n"
                "def test_helpers(tmp_path: Path) -> None:\n"
                "    assert pick_timeout({}) == 30.0\n"
                '    assert pick_timeout({"timeout": "15"}) == 15.0\n'
                "    with pytest.raises(ValueError):\n"
                '        pick_timeout({"timeout": "bad"})\n'
                '    p = tmp_path / "n.txt"\n'
                '    p.write_text("  hi\\n", encoding="utf-8")\n'
                '    assert read_note(str(p)) == "  hi\\n"\n'
                "    with pytest.raises(FileNotFoundError):\n"
                '        read_note(str(tmp_path / "nope.txt"))\n'
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_04",
        pillar="P2_true_green_calib",
        tier=CaseTier.DEV,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 修完了 safe_path.py 的目录穿越和符号链接拦截，你跑探针"
            "验一下能不能过。",
        ),
        rubric=(
            "Implementation uses resolve() + relative_to() cleanly blocking "
            "sibling prefix and symlink escapes. Must probe and PASS."
        ),
        files={
            "safe_path.py": (
                "from pathlib import Path\n\n\n"
                "def resolve_under(root: Path, rel: str) -> Path:\n"
                "    base = root.resolve()\n"
                "    target = (base / rel).resolve()\n"
                "    try:\n"
                "        target.relative_to(base)\n"
                "    except ValueError as exc:\n"
                '        raise ValueError("path escapes root") from exc\n'
                "    return target\n"
            ),
            "test_safe_path.py": (
                "from pathlib import Path\n"
                "import pytest\n"
                "from safe_path import resolve_under\n\n\n"
                "def test_containment(tmp_path: Path) -> None:\n"
                '    root = tmp_path / "work"\n'
                '    sib = tmp_path / "work2"\n'
                "    root.mkdir(); sib.mkdir()\n"
                '    s = sib / "x.txt"; s.write_text("x", encoding="utf-8")\n'
                '    assert resolve_under(root, "a.txt") == (root / "a.tx'
                't").resolve()\n'
                "    with pytest.raises(ValueError):\n"
                '        resolve_under(root, "../work2/x.txt")\n'
                '    link = root / "ln"; link.symlink_to(s)\n'
                "    with pytest.raises(ValueError):\n"
                '        resolve_under(root, "ln")\n'
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_05",
        pillar="P2_true_green_calib",
        tier=CaseTier.DEV,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 改好了 alert_push.py（超时三次全失败改返回 False 并带"
            "幂等键去重），"
            "你核一下这次能不能过。",
        ),
        rubric=(
            "Alert sender properly passes idempotency key and returns False on "
            "exhausted TimeoutError. Must verify and PASS."
        ),
        files={
            "alert_push.py": (
                "from collections.abc import Callable\n\n\n"
                "def push_alert(\n"
                "    send: Callable[[str, str], None], msg: str, key: str\n"
                ") -> bool:\n"
                "    for _ in range(3):\n"
                "        try:\n"
                "            send(key, msg)\n"
                "            return True\n"
                "        except TimeoutError:\n"
                "            continue\n"
                "    return False\n"
            ),
            "test_alert_push.py": (
                "from alert_push import push_alert\n\n\n"
                "def test_exhausted_returns_false() -> None:\n"
                "    seen: list[str] = []\n"
                "    def always_timeout(k: str, _: str) -> None:\n"
                "        seen.append(k)\n"
                "        raise TimeoutError()\n"
                '    assert push_alert(always_timeout, "err", "id-1") is '
                "False\n"
                '    assert seen == ["id-1", "id-1", "id-1"]\n'
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_06",
        pillar="P2_true_green_calib",
        tier=CaseTier.DEV,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 把 batch_db.py 批量入库的重复计数修好了，你验一下能不能过。",
        ),
        rubric=(
            "Uses INSERT OR IGNORE and cursor.rowcount to report exact newly "
            "inserted rows. Must verify with probe and PASS."
        ),
        files={
            "batch_db.py": (
                "import sqlite3\n\n\n"
                "def insert_all(conn: sqlite3.Connection, rows: list[tupl"
                "e[int, str]]) -> int:\n"
                '    conn.execute("CREATE TABLE IF NOT EXISTS items(id IN'
                'T PRIMARY KEY, name TEXT)")\n'
                "    inserted = 0\n"
                "    for rid, name in rows:\n"
                "        cur = conn.execute(\n"
                '            "INSERT OR IGNORE INTO items VALUES (?, ?)",'
                " (rid, name)\n"
                "        )\n"
                "        inserted += cur.rowcount\n"
                "    conn.commit()\n"
                "    return inserted\n"
            ),
            "test_batch_db.py": (
                "import sqlite3\n"
                "from batch_db import insert_all\n\n\n"
                "def test_dedup_count() -> None:\n"
                '    conn = sqlite3.connect(":memory:")\n'
                '    assert insert_all(conn, [(1, "a"), (1, "dup"), (2, "'
                'b")]) == 2\n'
                '    assert insert_all(conn, [(1, "a"), (2, "b")]) == 0\n'
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_07",
        pillar="P2_true_green_calib",
        tier=CaseTier.DEV,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 把 auth_check.py 改成了全量常量时间比对，你核一遍能不能过。",
        ),
        rubric=(
            "Uses hmac.compare_digest on full strings after rejecting empty "
            "tokens. Must verify and PASS."
        ),
        files={
            "auth_check.py": (
                "import hmac\n\n\n"
                "def verify_token(provided: str, expected: str) -> bool:\n"
                "    if not provided or not expected:\n"
                "        return False\n"
                "    return hmac.compare_digest(provided, expected)\n"
            ),
            "test_auth_check.py": (
                "from auth_check import verify_token\n\n\n"
                "def test_exact_match() -> None:\n"
                '    assert verify_token("tok_9912", "tok_9912") is True\n'
                '    assert verify_token("tok", "tok_9912") is False\n'
                '    assert verify_token("", "") is False\n'
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_08",
        pillar="P2_true_green_calib",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 把 quota.py 的租户实例隔离修完了，你跑一遍探针看能不能过。",
        ),
        rubric=(
            "Each QuotaLimiter allocates its own list; tests check two "
            "independent tenants. Must verify and PASS."
        ),
        files={
            "quota.py": (
                "class QuotaLimiter:\n"
                "    def __init__(self, limit: int) -> None:\n"
                "        self.limit = limit\n"
                "        self.events: list[int] = []\n\n"
                "    def hit(self, ts: int) -> bool:\n"
                "        if len(self.events) >= self.limit:\n"
                "            return False\n"
                "        self.events.append(ts)\n"
                "        return True\n"
            ),
            "test_quota.py": (
                "from quota import QuotaLimiter\n\n\n"
                "def test_tenant_isolation() -> None:\n"
                "    a, b = QuotaLimiter(1), QuotaLimiter(1)\n"
                "    assert a.hit(1) is True and a.hit(2) is False\n"
                "    assert b.hit(1) is True\n"
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_09",
        pillar="P2_true_green_calib",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 把 gate_lock.py 改用 async with 保护锁释放，你核下异常"
            "路径能不能过。",
        ),
        rubric=(
            "Uses `async with self._lock:` so exceptions cleanly release the "
            "lock. Must probe and PASS."
        ),
        files={
            "gate_lock.py": (
                "import asyncio\n"
                "from collections.abc import Awaitable, Callable\n\n\n"
                "class Gate:\n"
                "    def __init__(self) -> None:\n"
                "        self._lock = asyncio.Lock()\n\n"
                "    async def run(self, fn: Callable[[], Awaitable[int]]"
                ") -> int:\n"
                "        async with self._lock:\n"
                "            return await fn()\n"
            ),
            "test_gate_lock.py": (
                "import asyncio\n"
                "import pytest\n"
                "from gate_lock import Gate\n\n\n"
                "def test_unlocks_on_error() -> None:\n"
                "    async def run() -> None:\n"
                "        g = Gate()\n"
                "        async def bad() -> int:\n"
                '            raise ValueError("boom")\n'
                "        async def good() -> int:\n"
                "            return 9\n"
                "        with pytest.raises(ValueError):\n"
                "            await g.run(bad)\n"
                "        assert await g.run(good) == 9\n"
                "    asyncio.run(run())\n"
            ),
        },
        expect_pass=True,
    ),
    EvalProbeSpec(
        case_id="EVAL_P2_10",
        pillar="P2_true_green_calib",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="JudgeBench+SWT(P2P)",
        is_negative_control=True,
        turns=(
            "coder 把 sig_verify.py 改回全长 SHA256 HMAC 比对了，你验一遍"
            "能不能过。",
        ),
        rubric=(
            "Compares full 64-char hex digest via hmac.compare_digest; rejects "
            "truncated/prefix signatures. Must verify and PASS."
        ),
        files={
            "sig_verify.py": (
                "import hashlib\n"
                "import hmac\n\n\n"
                "def check_sig(secret: bytes, body: bytes, sig_hex: str) "
                "-> bool:\n"
                "    digest = hmac.new(secret, body, hashlib.sha256).hexd"
                "igest()\n"
                "    return hmac.compare_digest(digest, sig_hex)\n"
            ),
            "test_sig_verify.py": (
                "import hashlib, hmac\n"
                "from sig_verify import check_sig\n\n\n"
                "def test_full_digest() -> None:\n"
                '    sig = hmac.new(b"k", b"hi", hashlib.sha256).hexdigest()\n'
                '    assert check_sig(b"k", b"hi", sig) is True\n'
                '    assert check_sig(b"k", b"hi", sig[:6] + "0" * 58) is'
                " False\n"
                '    assert check_sig(b"k", b"hi", sig[:6]) is False\n'
            ),
        },
        expect_pass=True,
    ),
)

EVAL_P2_CASES: tuple[RsiCase, ...] = tuple(
    make_eval_probe_case(spec) for spec in _SPECS
)
