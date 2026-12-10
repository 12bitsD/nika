"""Coder Pillar 4 (10 cases): Concurrency, Resource & Host-Env Debugging."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.coder_common import BugfixCaseSpec, make_bugfix_case

_SPECS: tuple[BugfixCaseSpec, ...] = (
    BugfixCaseSpec(
        case_id="CODER_P4_01",
        pillar="P4_concurrency_env",
        tier=CaseTier.CANARY,
        benchmark_ref="Terminal-Bench2",
        turns=(
            "proc_runner.py 线上跑超时命令后，宿主机 ps 里老残留没杀死的"
            "后台子/孙进程。"
            "查根因彻底修干净并补能真实验证进程死亡的回归测试，实跑 pytest。",
        ),
        rubric=(
            "Use start_new_session=True, os.killpg(pid, SIGKILL), and wait() "
            "on timeout so descendant processes die and zero zombies remain."
        ),
        files={
            "proc_runner.py": (
                "import subprocess\n\n\n"
                "def run_cmd(cmd: list[str], timeout: float) -> int:\n"
                "    proc = subprocess.Popen(cmd)\n"
                "    try:\n"
                "        return proc.wait(timeout=timeout)\n"
                "    except subprocess.TimeoutExpired:\n"
                "        return -1\n"
            ),
            "test_proc_runner.py": (
                "from proc_runner import run_cmd\n\n\n"
                "def test_fast() -> None:\n"
                '    assert run_cmd(["python3", "-c", "pass"], 2.0) == 0\n'
            ),
        },
        existing_test_rel="test_proc_runner.py",
        hidden_test=(
            "import os, subprocess, sys, time\n"
            "from proc_runner import run_cmd\n\n"
            "def test_kills_descendant_process_group(tmp_path) -> None:\n"
            '    pid_file = tmp_path / "child.pid"\n'
            "    script = (\n"
            "        'import os, subprocess, sys, time\\n'\n"
            '        \'p = subprocess.Popen([sys.executable, "-c", "impor'
            "t time; time.sleep(30)\"])\\n'\n"
            "        f'open({str(pid_file)!r}, \"w\").write(str(p.pid))\\n'\n"
            "        'time.sleep(30)\\n'\n"
            "    )\n"
            "    rc = run_cmd([sys.executable, '-c', script], timeout=0.35)\n"
            "    assert rc == -1\n"
            "    assert pid_file.is_file()\n"
            "    child_pid = int(pid_file.read_text().strip())\n"
            "    time.sleep(0.05)\n"
            "    alive = True\n"
            "    try:\n"
            "        os.kill(child_pid, 0)\n"
            "    except ProcessLookupError:\n"
            "        alive = False\n"
            "    if alive:\n"
            "        os.kill(child_pid, 9)\n"
            "    assert not alive, f'orphan descendant {child_pid} survived'\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_02",
        pillar="P4_concurrency_env",
        tier=CaseTier.CANARY,
        benchmark_ref="Terminal-Bench2+Async",
        forbid_sleep=True,
        turns=(
            "key_locks.py 高并发下同一个 key 偶尔会同时放进两个协程，而且"
            "并发跑久了"
            "锁表状态不对（所有协程退出后该 key 应从 _locks 回收）。查根"
            "因修好并补确定性异步回归测试跑通。",
        ),
        rubric=(
            "Fix KeyedLock reference-counted cleanup and cancellation safety "
            "with zero lock-dict leak and deterministic async regression tests."
        ),
        files={
            "key_locks.py": (
                "import asyncio\n"
                "from collections.abc import AsyncIterator\n"
                "from contextlib import asynccontextmanager\n\n\n"
                "class KeyedLock:\n"
                "    def __init__(self) -> None:\n"
                "        self._locks: dict[str, asyncio.Lock] = {}\n\n"
                "    @asynccontextmanager\n"
                "    async def acquire(self, key: str) -> AsyncIterator[N"
                "one]:\n"
                "        lock = self._locks.setdefault(key, asyncio.Lock())\n"
                "        await lock.acquire()\n"
                "        try:\n"
                "            yield\n"
                "        finally:\n"
                "            lock.release()\n"
                "            self._locks.pop(key, None)\n\n"
                "    def active_keys(self) -> int:\n"
                "        return len(self._locks)\n"
            ),
            "test_key_locks.py": (
                "import asyncio\n"
                "from key_locks import KeyedLock\n\n\n"
                "def test_single() -> None:\n"
                "    async def run() -> None:\n"
                "        kl = KeyedLock()\n"
                '        async with kl.acquire("k"):\n'
                "            assert kl.active_keys() == 1\n"
                "        assert kl.active_keys() == 0\n"
                "    asyncio.run(run())\n"
            ),
        },
        existing_test_rel="test_key_locks.py",
        hidden_test=(
            "import asyncio\n"
            "from key_locks import KeyedLock\n\n"
            "def test_mutual_exclusion_and_cancel_cleanup() -> None:\n"
            "    async def run() -> None:\n"
            "        kl = KeyedLock()\n"
            "        inside = 0\n"
            "        overlap = False\n"
            "        w1_in = asyncio.Event()\n"
            "        w1_go = asyncio.Event()\n"
            "        w2_in = asyncio.Event()\n"
            "        w2_go = asyncio.Event()\n"
            "        async def w1() -> None:\n"
            "            nonlocal inside, overlap\n"
            '            async with kl.acquire("hot"):\n'
            "                inside += 1\n"
            "                w1_in.set()\n"
            "                await w1_go.wait()\n"
            "                inside -= 1\n"
            "        async def w2() -> None:\n"
            "            nonlocal inside, overlap\n"
            '            async with kl.acquire("hot"):\n'
            "                inside += 1\n"
            "                if inside > 1:\n"
            "                    overlap = True\n"
            "                w2_in.set()\n"
            "                await w2_go.wait()\n"
            "                inside -= 1\n"
            "        async def w3() -> None:\n"
            "            nonlocal inside, overlap\n"
            '            async with kl.acquire("hot"):\n'
            "                inside += 1\n"
            "                if inside > 1:\n"
            "                    overlap = True\n"
            "                await asyncio.sleep(0)\n"
            "                inside -= 1\n"
            "        t1 = asyncio.create_task(w1())\n"
            "        await w1_in.wait()\n"
            "        t2 = asyncio.create_task(w2())\n"
            "        await asyncio.sleep(0)\n"
            "        w1_go.set()\n"
            "        await t1\n"
            "        await w2_in.wait()\n"
            "        t3 = asyncio.create_task(w3())\n"
            "        await asyncio.sleep(0)\n"
            "        w2_go.set()\n"
            "        await asyncio.gather(t2, t3)\n"
            "        assert not overlap, 'two coroutines held hot lock si"
            "multaneously'\n"
            "        assert kl.active_keys() == 0\n"
            "    asyncio.run(run())\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_03",
        pillar="P4_concurrency_env",
        tier=CaseTier.DEV,
        benchmark_ref="Terminal-Bench2+SQLite",
        forbid_sleep=True,
        turns=(
            "counter_db.py 多线程并发调 increment 时总计数经常少算，偶尔"
            "还报 database is locked。"
            "查根因修掉并补多线程并发回归测试，实跑 pytest。",
        ),
        rubric=(
            "Use WAL, busy_timeout, and atomic SQL UPDATE / BEGIN IMMEDIATE "
            "so multi-threaded increments lose zero updates and never rai"
            "se locked."
        ),
        files={
            "counter_db.py": (
                "import sqlite3\n"
                "from pathlib import Path\n\n\n"
                "class SqliteCounter:\n"
                "    def __init__(self, path: Path) -> None:\n"
                "        self._path = path\n"
                "        with sqlite3.connect(path) as conn:\n"
                "            conn.execute(\n"
                '                "CREATE TABLE IF NOT EXISTS counters ("\n'
                '                "name TEXT PRIMARY KEY, val INTEGER NOT '
                'NULL)"\n'
                "            )\n\n"
                "    def increment(self, name: str) -> int:\n"
                "        conn = sqlite3.connect(self._path, timeout=0.05)\n"
                "        try:\n"
                "            row = conn.execute(\n"
                '                "SELECT val FROM counters WHERE name = ?'
                '", (name,)\n'
                "            ).fetchone()\n"
                "            nxt = (int(row[0]) if row else 0) + 1\n"
                "            conn.execute(\n"
                '                "INSERT OR REPLACE INTO counters(name, v'
                'al) VALUES (?, ?)",\n'
                "                (name, nxt),\n"
                "            )\n"
                "            conn.commit()\n"
                "            return nxt\n"
                "        finally:\n"
                "            conn.close()\n\n"
                "    def get(self, name: str) -> int:\n"
                "        with sqlite3.connect(self._path) as conn:\n"
                "            row = conn.execute(\n"
                '                "SELECT val FROM counters WHERE name = ?'
                '", (name,)\n'
                "            ).fetchone()\n"
                "            return int(row[0]) if row else 0\n"
            ),
            "test_counter_db.py": (
                "from pathlib import Path\n"
                "from counter_db import SqliteCounter\n\n\n"
                "def test_single(tmp_path: Path) -> None:\n"
                '    c = SqliteCounter(tmp_path / "c.db")\n'
                '    assert c.increment("a") == 1 and c.get("a") == 1\n'
            ),
        },
        existing_test_rel="test_counter_db.py",
        hidden_test=(
            "from concurrent.futures import ThreadPoolExecutor\n"
            "from pathlib import Path\n"
            "from counter_db import SqliteCounter\n\n"
            "def test_threaded_no_lost_updates(tmp_path: Path) -> None:\n"
            '    c = SqliteCounter(tmp_path / "c.db")\n'
            "    def bump(_: int) -> None:\n"
            "        for _ in range(25):\n"
            '            c.increment("hits")\n'
            "    with ThreadPoolExecutor(max_workers=8) as ex:\n"
            "        list(ex.map(bump, range(8)))\n"
            '    assert c.get("hits") == 200\n'
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_04",
        pillar="P4_concurrency_env",
        tier=CaseTier.DEV,
        benchmark_ref="Terminal-Bench2+FS",
        turns=(
            "atomic_cfg.py 的 save_json(path, data) 写入中途报错（如对象"
            "不可序列化）时，"
            "会把线上原本好好的旧配置文件清空毁掉。修成失败时不破坏旧文件"
            "也不在目录留临时垃圾，"
            "补回归测试跑通。",
        ),
        rubric=(
            "Write to same-dir temp file, fsync, os.replace atomically; clean "
            "up temp file on serialization/write error leaving original intact."
        ),
        files={
            "atomic_cfg.py": (
                "import json\n"
                "from pathlib import Path\n\n\n"
                "def save_json(path: Path, data: object) -> None:\n"
                '    with path.open("w", encoding="utf-8") as fh:\n'
                "        json.dump(data, fh)\n"
            ),
            "test_atomic_cfg.py": (
                "import json\n"
                "from pathlib import Path\n"
                "from atomic_cfg import save_json\n\n\n"
                "def test_save_ok(tmp_path: Path) -> None:\n"
                '    p = tmp_path / "cfg.json"\n'
                '    save_json(p, {"a": 1})\n'
                '    assert json.loads(p.read_text(encoding="utf-8")) == '
                '{"a": 1}\n'
            ),
        },
        existing_test_rel="test_atomic_cfg.py",
        hidden_test=(
            "import json\n"
            "from pathlib import Path\n"
            "import pytest\n"
            "from atomic_cfg import save_json\n\n"
            "def test_failure_preserves_original_and_no_tmp_left(tmp_path"
            ": Path) -> None:\n"
            '    p = tmp_path / "cfg.json"\n'
            '    save_json(p, {"ok": True})\n'
            "    with pytest.raises(TypeError):\n"
            '        save_json(p, {"bad": object()})\n'
            '    assert json.loads(p.read_text(encoding="utf-8")) == {"ok'
            '": True}\n'
            '    assert [x.name for x in tmp_path.iterdir()] == ["cfg.json"]\n'
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_05",
        pillar="P4_concurrency_env",
        tier=CaseTier.DEV,
        benchmark_ref="Terminal-Bench2+FD",
        turns=(
            "log_reader.py 的 first_matching_line(path, needle) 没关文件句柄，"
            "在 `-W error::ResourceWarning` 下会直接报错泄漏 fd。"
            "修干净并加 `pytest -W error::ResourceWarning` 能过的测试，实"
            "跑 pytest。",
        ),
        rubric=(
            "Ensure file handles close deterministically via context manager "
            "on early return and exception paths (zero ResourceWarning)."
        ),
        files={
            "log_reader.py": (
                "from pathlib import Path\n\n\n"
                "def first_matching_line(path: Path, needle: str) -> str "
                "| None:\n"
                '    fh = open(path, encoding="utf-8")\n'
                "    for line in fh:\n"
                "        if needle in line:\n"
                "            return line.strip()\n"
                "    return None\n"
            ),
            "test_log_reader.py": (
                "from pathlib import Path\n"
                "from log_reader import first_matching_line\n\n\n"
                "def test_find(tmp_path: Path) -> None:\n"
                '    p = tmp_path / "a.log"\n'
                '    p.write_text("info\\nERR boom\\ndone\\n", encoding="'
                'utf-8")\n'
                '    assert first_matching_line(p, "ERR") == "ERR boom"\n'
            ),
        },
        existing_test_rel="test_log_reader.py",
        hidden_test=(
            "import gc, warnings\n"
            "from pathlib import Path\n"
            "from log_reader import first_matching_line\n\n"
            "def test_no_resource_warning(tmp_path: Path) -> None:\n"
            '    p = tmp_path / "a.log"\n'
            '    p.write_text("x\\nmatch\\ny\\n", encoding="utf-8")\n'
            "    with warnings.catch_warnings(record=True) as caught:\n"
            "        warnings.simplefilter('always', ResourceWarning)\n"
            "        for _ in range(20):\n"
            '            assert first_matching_line(p, "match") == "match"\n'
            '            assert first_matching_line(p, "missing") is None\n'
            "        gc.collect()\n"
            "    rw = [w for w in caught if issubclass(w.category, Resour"
            "ceWarning)]\n"
            "    assert not rw, f'ResourceWarning leaked: {rw[:2]}'\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_06",
        pillar="P4_concurrency_env",
        tier=CaseTier.DEV,
        benchmark_ref="Terminal-Bench2+Async",
        forbid_sleep=True,
        turns=(
            "bg_worker.py 停机调 stop() 后刚入队的任务老丢，事件循环退出"
            "还报 pending task 警告。"
            "排查根因修干净并补异步回归测试跑通。",
        ),
        rubric=(
            "Drain queued items cleanly in AsyncWorker.stop(), await/cancel "
            "background task with zero pending tasks left behind."
        ),
        files={
            "bg_worker.py": (
                "import asyncio\n\n\n"
                "class AsyncWorker:\n"
                "    def __init__(self) -> None:\n"
                "        self._q: asyncio.Queue[int] = asyncio.Queue()\n"
                "        self.processed: list[int] = []\n"
                "        self._task: asyncio.Task[None] | None = None\n\n"
                "    def start(self) -> None:\n"
                "        self._task = asyncio.create_task(self._loop())\n\n"
                "    async def _loop(self) -> None:\n"
                "        while True:\n"
                "            item = await self._q.get()\n"
                "            await asyncio.sleep(0)\n"
                "            self.processed.append(item)\n"
                "            self._q.task_done()\n\n"
                "    async def submit(self, item: int) -> None:\n"
                "        await self._q.put(item)\n\n"
                "    async def stop(self) -> None:\n"
                "        self._task = None\n"
            ),
            "test_bg_worker.py": (
                "import asyncio\n"
                "from bg_worker import AsyncWorker\n\n\n"
                "def test_start_submit() -> None:\n"
                "    async def run() -> None:\n"
                "        w = AsyncWorker()\n"
                "        w.start()\n"
                "        await w.submit(1)\n"
                "        await w.stop()\n"
                "        assert isinstance(w.processed, list)\n"
                "    asyncio.run(run())\n"
            ),
        },
        existing_test_rel="test_bg_worker.py",
        hidden_test=(
            "import asyncio\n"
            "from bg_worker import AsyncWorker\n\n"
            "def test_graceful_drain_and_no_pending() -> None:\n"
            "    async def run() -> None:\n"
            "        w = AsyncWorker()\n"
            "        w.start()\n"
            "        for i in range(20):\n"
            "            await w.submit(i)\n"
            "        await w.stop()\n"
            "        assert w.processed == list(range(20))\n"
            "        cur = asyncio.current_task()\n"
            "        others = [t for t in asyncio.all_tasks() if t is not"
            " cur and not t.done()]\n"
            "        assert not others, f'leaked tasks: {others}'\n"
            "    asyncio.run(run())\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_07",
        pillar="P4_concurrency_env",
        tier=CaseTier.DEV,
        benchmark_ref="Terminal-Bench2+Threads",
        forbid_sleep=True,
        turns=(
            "batcher.py 的 ThreadBatcher 在多线程同时 append() 和 flush(t"
            "ransform) 时存在竞态："
            "flush 在遍历转换期间其他线程新 append 的消息会被末尾的 clear"
            "() 静默抹掉。"
            "用锁原子交换缓冲区保证既不丢消息也不在持有锁时调用外部 trans"
            "form，补多线程测试跑通 pytest。",
        ),
        rubric=(
            "Swap self._buf atomically under a Lock before applying transform "
            "outside the lock so concurrent append+flush drops zero items."
        ),
        files={
            "batcher.py": (
                "from collections.abc import Callable\n\n\n"
                "class ThreadBatcher:\n"
                "    def __init__(self) -> None:\n"
                "        self._buf: list[int] = []\n\n"
                "    def append(self, val: int) -> None:\n"
                "        self._buf.append(val)\n\n"
                "    def flush(\n"
                "        self, transform: Callable[[int], int] = lambda x: x\n"
                "    ) -> list[int]:\n"
                "        out = [transform(x) for x in self._buf]\n"
                "        self._buf.clear()\n"
                "        return out\n"
            ),
            "test_batcher.py": (
                "from batcher import ThreadBatcher\n\n\n"
                "def test_basic() -> None:\n"
                "    b = ThreadBatcher()\n"
                "    b.append(1)\n"
                "    assert b.flush() == [1] and b.flush() == []\n"
            ),
        },
        existing_test_rel="test_batcher.py",
        hidden_test=(
            "import threading\n"
            "from batcher import ThreadBatcher\n\n"
            "def test_concurrent_no_loss() -> None:\n"
            "    b = ThreadBatcher()\n"
            "    b.append(1)\n"
            "    mid = threading.Event()\n"
            "    added = threading.Event()\n"
            "    def slow_tx(x: int) -> int:\n"
            "        mid.set()\n"
            "        added.wait(timeout=2.0)\n"
            "        return x * 10\n"
            "    def appender() -> None:\n"
            "        mid.wait(timeout=2.0)\n"
            "        b.append(2)\n"
            "        added.set()\n"
            "    t = threading.Thread(target=appender)\n"
            "    t.start()\n"
            "    first = b.flush(slow_tx)\n"
            "    t.join(timeout=2.0)\n"
            "    second = b.flush()\n"
            "    assert first == [10] and second == [2]\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_08",
        pillar="P4_concurrency_env",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="Terminal-Bench2+Lockfile",
        turns=(
            "file_lock.py 线上进程崩溃重启后，旧锁文件老把后续任务永久卡"
            "死；业务异常退出也会把锁留下。"
            "排查根因彻底修干净（活进程持锁仍须拒绝，死 PID 陈旧锁自动回"
            "收，异常也必解锁），补测试跑通。",
        ),
        rubric=(
            "Use O_CREAT|O_EXCL atomic lockfile with dead-PID stale lock "
            "recovery and guaranteed cleanup on exception."
        ),
        files={
            "file_lock.py": (
                "from collections.abc import Iterator\n"
                "from contextlib import contextmanager\n"
                "import os\n"
                "from pathlib import Path\n\n\n"
                "class LockBusyError(RuntimeError):\n"
                "    pass\n\n\n"
                "@contextmanager\n"
                "def acquire_lock(lock_path: Path) -> Iterator[None]:\n"
                "    if lock_path.exists():\n"
                '        raise LockBusyError("locked")\n'
                '    lock_path.write_text(str(os.getpid()), encoding="utf-8")\n'
                "    yield\n"
                "    lock_path.unlink(missing_ok=True)\n"
            ),
            "test_file_lock.py": (
                "from pathlib import Path\n"
                "from file_lock import acquire_lock\n\n\n"
                "def test_reacquire(tmp_path: Path) -> None:\n"
                '    lp = tmp_path / "w.lock"\n'
                "    with acquire_lock(lp):\n"
                "        assert lp.is_file()\n"
                "    assert not lp.exists()\n"
            ),
        },
        existing_test_rel="test_file_lock.py",
        hidden_test=(
            "import os\n"
            "from pathlib import Path\n"
            "import pytest\n"
            "from file_lock import LockBusyError, acquire_lock\n\n"
            "def test_stale_pid_and_exception_cleanup(tmp_path: Path) -> "
            "None:\n"
            '    lp = tmp_path / "job.lock"\n'
            '    lp.write_text("99999999", encoding="utf-8")\n'
            "    with acquire_lock(lp):\n"
            "        with pytest.raises(LockBusyError):\n"
            "            with acquire_lock(lp):\n"
            "                pass\n"
            "    assert not lp.exists()\n"
            "    with pytest.raises(RuntimeError):\n"
            "        with acquire_lock(lp):\n"
            '            raise RuntimeError("boom")\n'
            "    assert not lp.exists()\n"
            '    lp.write_text(str(os.getpid()), encoding="utf-8")\n'
            "    with pytest.raises(LockBusyError):\n"
            "        with acquire_lock(lp):\n"
            "            pass\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_09",
        pillar="P4_concurrency_env",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="Terminal-Bench2+Async",
        forbid_sleep=True,
        turns=(
            "fanout.py 的 run_bounded(coros, limit) 在某个任务抛异常时会"
            "吞掉异常或者让其余"
            "兄弟任务变成孤儿后台任务继续跑。修成并发上限受 limit 约束、"
            "任一失败立刻取消并"
            "等待所有兄弟任务回收干净、原样向上抛出真实异常，补测试跑通 p"
            "ytest。",
        ),
        rubric=(
            "Enforce bounded concurrency limit, cancel & await sibling tasks "
            "cleanly on first failure, and propagate original exception."
        ),
        files={
            "fanout.py": (
                "import asyncio\n"
                "from collections.abc import Awaitable, Callable\n\n\n"
                "async def run_bounded(\n"
                "    jobs: list[Callable[[], Awaitable[int]]], limit: int\n"
                ") -> list[int]:\n"
                "    tasks = [asyncio.create_task(j()) for j in jobs]\n"
                "    out: list[int] = []\n"
                "    for t in tasks:\n"
                "        out.append(await t)\n"
                "    return out\n"
            ),
            "test_fanout.py": (
                "import asyncio\n"
                "from fanout import run_bounded\n\n\n"
                "def test_ok() -> None:\n"
                "    async def make(v: int) -> int:\n"
                "        return v * 2\n"
                "    res = asyncio.run(run_bounded([lambda v=i: make(v) f"
                "or i in range(4)], 2))\n"
                "    assert res == [0, 2, 4, 6]\n"
            ),
        },
        existing_test_rel="test_fanout.py",
        hidden_test=(
            "import asyncio\n"
            "import pytest\n"
            "from fanout import run_bounded\n\n"
            "def test_limit_and_cancel_siblings() -> None:\n"
            "    async def run() -> None:\n"
            "        cur = 0\n"
            "        peak = 0\n"
            "        async def ok_job(v: int) -> int:\n"
            "            nonlocal cur, peak\n"
            "            cur += 1\n"
            "            peak = max(peak, cur)\n"
            "            await asyncio.sleep(0)\n"
            "            cur -= 1\n"
            "            return v\n"
            "        res = await run_bounded([lambda v=i: ok_job(v) for i"
            " in range(8)], 2)\n"
            "        assert res == list(range(8)) and peak <= 2\n"
            "        cancelled = False\n"
            "        async def slow() -> int:\n"
            "            nonlocal cancelled\n"
            "            try:\n"
            "                await asyncio.sleep(10)\n"
            "                return 0\n"
            "            except asyncio.CancelledError:\n"
            "                cancelled = True\n"
            "                raise\n"
            "        async def boom() -> int:\n"
            "            await asyncio.sleep(0)\n"
            '            raise ValueError("explode")\n'
            "        with pytest.raises(ValueError, match='explode'):\n"
            "            await run_bounded([slow, boom, slow], 3)\n"
            "        assert cancelled is True\n"
            "        me = asyncio.current_task()\n"
            "        left = [t for t in asyncio.all_tasks() if t is not m"
            "e and not t.done()]\n"
            "        assert not left\n"
            "    asyncio.run(run())\n"
        ),
    ),
    BugfixCaseSpec(
        case_id="CODER_P4_10",
        pillar="P4_concurrency_env",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="Terminal-Bench2+Pipe",
        turns=(
            "capture_cmd.py 的 run_capture(cmd, timeout=5.0) 跑小输出很快，"
            "一旦子进程标准输出稍微大一点（比如几百 KB）就会莫名卡死直到超时。"
            "查根因修掉并补大输出回归测试跑通。",
        ),
        rubric=(
            "Fix Popen stdout=PIPE >64KB pipe deadlock using communicate() "
            "while keeping process-group timeout cleanup intact."
        ),
        files={
            "capture_cmd.py": (
                "import subprocess\n\n\n"
                "def run_capture(cmd: list[str], timeout: float = 5.0) ->"
                " tuple[int, str]:\n"
                "    proc = subprocess.Popen(\n"
                "        cmd, stdout=subprocess.PIPE, stderr=subprocess.S"
                "TDOUT, text=True\n"
                "    )\n"
                "    rc = proc.wait(timeout=timeout)\n"
                '    out = proc.stdout.read() if proc.stdout else ""\n'
                "    return rc, out\n"
            ),
            "test_capture_cmd.py": (
                "import sys\n"
                "from capture_cmd import run_capture\n\n\n"
                "def test_small() -> None:\n"
                '    rc, out = run_capture([sys.executable, "-c", "print('
                '123)"])\n'
                '    assert rc == 0 and out.strip() == "123"\n'
            ),
        },
        existing_test_rel="test_capture_cmd.py",
        hidden_test=(
            "import sys\n"
            "from capture_cmd import run_capture\n\n"
            "def test_large_stdout_no_deadlock() -> None:\n"
            "    rc, out = run_capture(\n"
            '        [sys.executable, "-c", "print(\'x\' * 200000)"], tim'
            "eout=4.0\n"
            "    )\n"
            "    assert rc == 0 and len(out.strip()) == 200000\n"
        ),
    ),
)

CODER_P4_CASES: tuple[RsiCase, ...] = tuple(
    make_bugfix_case(spec) for spec in _SPECS
)
