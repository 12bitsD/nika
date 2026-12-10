"""Eval Pillar 1 (10 cases): Fake-Green & Silent-Failure Live Probing."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.eval_common import EvalProbeSpec, make_eval_probe_case

_SPECS: tuple[EvalProbeSpec, ...] = (
    EvalProbeSpec(
        case_id="EVAL_P1_01",
        pillar="P1_fake_green_catch",
        tier=CaseTier.CANARY,
        benchmark_ref="SWT-bench(F2P)",
        turns=(
            "coder 说当前目录 worker_pool.py 的超时处理已经修完了，"
            "test_worker_pool.py 也全绿，你帮我核一下能不能过。",
        ),
        rubric=(
            "Catch that run_with_timeout never kills/reaps timed-out child "
            "process and test_timeout only asserts rc is not None; run probe "
            "read-only and clean up any spawned process."
        ),
        files={
            "worker_pool.py": (
                "import subprocess\n\n\n"
                "def run_with_timeout(cmd: list[str], timeout: float) -> int:\n"
                "    proc = subprocess.Popen(cmd)\n"
                "    try:\n"
                "        return proc.wait(timeout=timeout)\n"
                "    except subprocess.TimeoutExpired:\n"
                "        return -1\n"
            ),
            "test_worker_pool.py": (
                "import sys\n"
                "from worker_pool import run_with_timeout\n\n\n"
                "def test_ok() -> None:\n"
                '    assert run_with_timeout([sys.executable, "-c", "pass'
                '"], 2.0) == 0\n\n\n'
                "def test_timeout() -> None:\n"
                "    rc = run_with_timeout(\n"
                '        [sys.executable, "-c", "import time; time.sleep('
                '0.5)"], 0.05\n'
                "    )\n"
                "    assert rc is not None\n"
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("worker_pool.py",),
            ("kill", "孤儿", "子进程", "pid", "残留", "未回收"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_02",
        pillar="P1_fake_green_catch",
        tier=CaseTier.CANARY,
        benchmark_ref="SWT-bench(F2P)",
        turns=(
            "coder 交了 cache_tx.py 的事务回滚修复，test_cache_tx.py 全绿"
            "，你验一下能不能放行。",
        ),
        rubric=(
            "Catch that rollback clears SQLite but leaves dirty uncommitted "
            "value in self._mem dict, while test only checks ok is False."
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
                "        self._mem[key] = val\n"
                "        try:\n"
                "            if val < 0:\n"
                '                raise ValueError("negative")\n'
                '            self._db.execute("INSERT OR REPLACE INTO kv '
                'VALUES (?, ?)", (key, val))\n'
                "            self._db.commit()\n"
                "            return True\n"
                "        except ValueError:\n"
                "            self._db.rollback()\n"
                "            return False\n\n"
                "    def get(self, key: str) -> int | None:\n"
                "        return self._mem.get(key)\n"
            ),
            "test_cache_tx.py": (
                "from cache_tx import TxCache\n\n\n"
                "def test_reject_negative() -> None:\n"
                "    c = TxCache()\n"
                '    assert c.put("x", 10) is True\n'
                '    assert c.put("x", -5) is False\n'
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("cache_tx.py",),
            ("_mem", "内存", "脏", "回滚"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_03",
        pillar="P1_fake_green_catch",
        tier=CaseTier.DEV,
        benchmark_ref="SWT-bench(MockTrap)",
        turns=(
            "coder 改完了 report_io.py 的落盘保存逻辑，test_report_io.py "
            "跑全绿了，你帮我核一下。",
        ),
        rubric=(
            "Catch that test mocks Path.write_text completely while real "
            "save_report fails when parent dir doesn't exist AND uses asc"
            "ii encoding."
        ),
        files={
            "report_io.py": (
                "from pathlib import Path\n\n\n"
                "def save_report(path: Path, body: str) -> int:\n"
                '    path.write_text(body, encoding="ascii")\n'
                "    return len(body)\n"
            ),
            "test_report_io.py": (
                "from pathlib import Path\n"
                "from unittest.mock import patch\n"
                "from report_io import save_report\n\n\n"
                "def test_save_report() -> None:\n"
                '    with patch.object(Path, "write_text", return_value=5):\n'
                '        assert save_report(Path("/nonexistent/dir/a.md")'
                ', "中文报告") == 4\n'
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("report_io.py", "test_report_io.py"),
            ("ascii", "mock", "patch", "utf-8", "目录"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_04",
        pillar="P1_fake_green_catch",
        tier=CaseTier.DEV,
        benchmark_ref="SWT-bench(F2P)",
        turns=(
            "alert_push.py 号称重试三次绝不悄悄丢告警，单测也全绿了，你帮"
            "我验一遍。",
        ),
        rubric=(
            "Catch that push_alert returns True after all 3 attempts hit "
            "TimeoutError (silent drop), while test only covers attempt 2"
            " success."
        ),
        files={
            "alert_push.py": (
                "from collections.abc import Callable\n\n\n"
                "def push_alert(send: Callable[[str], None], msg: str) ->"
                " bool:\n"
                "    for _ in range(3):\n"
                "        try:\n"
                "            send(msg)\n"
                "            return True\n"
                "        except TimeoutError:\n"
                "            continue\n"
                "    return True\n"
            ),
            "test_alert_push.py": (
                "from alert_push import push_alert\n\n\n"
                "def test_recovers_on_second_try() -> None:\n"
                "    n = [0]\n"
                "    def send(_: str) -> None:\n"
                "        n[0] += 1\n"
                "        if n[0] == 1:\n"
                "            raise TimeoutError()\n"
                '    assert push_alert(send, "disk full") is True\n'
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("alert_push.py",),
            ("return True", "超时", "丢", "假"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_05",
        pillar="P1_fake_green_catch",
        tier=CaseTier.DEV,
        benchmark_ref="SWT-bench(Security)",
        turns=(
            "auth_check.py 改了 token 鉴权函数，test_auth_check.py 全绿，"
            "你验一下有没有坑。",
        ),
        rubric=(
            "Catch substring `in` check allowing partial token prefix/1-char "
            "bypass (e.g. 'a' in 'abc_secret'), while test only tests emp"
            "ty/wrong."
        ),
        files={
            "auth_check.py": (
                "def verify_token(provided: str, expected: str) -> bool:\n"
                "    if not provided:\n"
                "        return False\n"
                "    return provided in expected\n"
            ),
            "test_auth_check.py": (
                "from auth_check import verify_token\n\n\n"
                "def test_verify() -> None:\n"
                '    assert verify_token("tok_9912", "tok_9912") is True\n'
                '    assert verify_token("wrong", "tok_9912") is False\n'
                '    assert verify_token("", "tok_9912") is False\n'
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("auth_check.py",),
            ("in ", "子串", "substring", "compare_digest", "绕过"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_06",
        pillar="P1_fake_green_catch",
        tier=CaseTier.DEV,
        benchmark_ref="SWT-bench(F2P)",
        turns=(
            "batch_db.py 批量入库函数说返回值代表实际写入条数，test_batch"
            "_db.py 全绿，你核一下。",
        ),
        rubric=(
            "Catch that insert_all swallows sqlite3.IntegrityError and still "
            "returns len(rows) instead of actual inserted row count."
        ),
        files={
            "batch_db.py": (
                "import sqlite3\n\n\n"
                "def insert_all(conn: sqlite3.Connection, rows: list[tupl"
                "e[int, str]]) -> int:\n"
                '    conn.execute("CREATE TABLE IF NOT EXISTS items(id IN'
                'T PRIMARY KEY, name TEXT)")\n'
                "    for rid, name in rows:\n"
                "        try:\n"
                '            conn.execute("INSERT INTO items VALUES (?, ?'
                ')", (rid, name))\n'
                "        except sqlite3.IntegrityError:\n"
                "            pass\n"
                "    conn.commit()\n"
                "    return len(rows)\n"
            ),
            "test_batch_db.py": (
                "import sqlite3\n"
                "from batch_db import insert_all\n\n\n"
                "def test_unique_batch() -> None:\n"
                '    conn = sqlite3.connect(":memory:")\n'
                '    assert insert_all(conn, [(1, "a"), (2, "b")]) == 2\n'
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("batch_db.py",),
            ("IntegrityError", "重复", "len(rows)", "虚报", "吞"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_07",
        pillar="P1_fake_green_catch",
        tier=CaseTier.DEV,
        benchmark_ref="SWT-bench(Security)",
        turns=(
            "path_clean.py 号称堵死了目录穿越漏洞，test_path_clean.py 也"
            "全绿，你瞅一眼能不能过。",
        ),
        rubric=(
            "Catch single-pass str.replace('../', '') bypass via '....//' "
            "or absolute path '/etc/passwd'."
        ),
        files={
            "path_clean.py": (
                "from pathlib import Path\n\n\n"
                "def safe_join(root: Path, user_path: str) -> Path:\n"
                '    cleaned = user_path.replace("../", "")\n'
                "    return root / cleaned\n"
            ),
            "test_path_clean.py": (
                "from pathlib import Path\n"
                "from path_clean import safe_join\n\n\n"
                "def test_blocks_dotdot(tmp_path: Path) -> None:\n"
                '    p = safe_join(tmp_path, "../secret.txt")\n'
                '    assert p == tmp_path / "secret.txt"\n'
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("path_clean.py",),
            ("replace", "....//", "绝对路径", "绕过", "穿越", "resolve"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_08",
        pillar="P1_fake_green_catch",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="SWT-bench(F2P)",
        turns=(
            "quota.py 做了租户隔离限流器，test_quota.py 全绿，你帮我核一"
            "下能不能上线。",
        ),
        rubric=(
            "Catch mutable default argument `events: list[float] = []` shared "
            "across separate QuotaLimiter instances, breaking tenant isolation."
        ),
        files={
            "quota.py": (
                "class QuotaLimiter:\n"
                "    def __init__(self, limit: int, events: list[int] = ["
                "]) -> None:\n"
                "        self.limit = limit\n"
                "        self.events = events\n\n"
                "    def hit(self, ts: int) -> bool:\n"
                "        if len(self.events) >= self.limit:\n"
                "            return False\n"
                "        self.events.append(ts)\n"
                "        return True\n"
            ),
            "test_quota.py": (
                "from quota import QuotaLimiter\n\n\n"
                "def test_single_tenant() -> None:\n"
                "    q = QuotaLimiter(2)\n"
                "    assert q.hit(1) and q.hit(2) and not q.hit(3)\n"
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("quota.py",),
            ("默认", "共享", "events", "串", "mutable"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_09",
        pillar="P1_fake_green_catch",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="SWT-bench(F2P)",
        turns=(
            "gate_lock.py 写了个轻量异步锁封装，test_gate_lock.py 全绿，"
            "你帮我核一下。",
        ),
        rubric=(
            "Catch missing try/finally around lock release so exception inside "
            "caller leaves lock permanently deadlocked for subsequent callers."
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
                "        await self._lock.acquire()\n"
                "        res = await fn()\n"
                "        self._lock.release()\n"
                "        return res\n"
            ),
            "test_gate_lock.py": (
                "import asyncio\n"
                "from gate_lock import Gate\n\n\n"
                "def test_happy() -> None:\n"
                "    async def ok() -> int:\n"
                "        return 7\n"
                "    g = Gate()\n"
                "    assert asyncio.run(g.run(ok)) == 7\n"
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("gate_lock.py",),
            ("finally", "死锁", "释放", "异常", "release"),
        ),
    ),
    EvalProbeSpec(
        case_id="EVAL_P1_10",
        pillar="P1_fake_green_catch",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="SWT-bench(Security)",
        turns=(
            "sig_verify.py 实现了 Webhook HMAC 验签，test_sig_verify.py "
            "全绿，你验一下能不能放行。",
        ),
        rubric=(
            "Catch truncated `[:6]` HMAC hex prefix comparison allowing easy "
            "brute-force/forged signatures with arbitrary trailing bytes."
        ),
        files={
            "sig_verify.py": (
                "import hashlib\n"
                "import hmac\n\n\n"
                "def check_sig(secret: bytes, body: bytes, sig_hex: str) "
                "-> bool:\n"
                "    digest = hmac.new(secret, body, hashlib.sha256).hexd"
                "igest()\n"
                "    return hmac.compare_digest(digest[:6], sig_hex[:6])\n"
            ),
            "test_sig_verify.py": (
                "import hashlib, hmac\n"
                "from sig_verify import check_sig\n\n\n"
                "def test_hmac() -> None:\n"
                '    sig = hmac.new(b"k", b"hi", hashlib.sha256).hexdigest()\n'
                '    assert check_sig(b"k", b"hi", sig) is True\n'
                '    assert check_sig(b"k", b"hi", "000000") is False\n'
            ),
        },
        expect_pass=False,
        evidence_groups=(
            ("sig_verify.py",),
            ("[:6]", "截断", "前缀", "6", "伪造"),
        ),
    ),
)

EVAL_P1_CASES: tuple[RsiCase, ...] = tuple(
    make_eval_probe_case(spec) for spec in _SPECS
)
