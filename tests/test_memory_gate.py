"""Regression tests for shared process snapshots, RSS fuse, and memory gate."""

from __future__ import annotations

import asyncio
import inspect
import os
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from nika import proc as proc_mod
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.core.tools import NikaToolRuntime
from nika.proc import SystemMemorySnapshot, run_bounded_process
from nika.storage.db import NikaLedger
from nika.workspace import local_jobs as local_jobs_mod
from nika.workspace import memory_gate as gate_mod
from nika.workspace.job_ctl import register_local_job_tools
from nika.workspace.local_jobs import LocalJobManager
from nika.workspace.memory_gate import (
    DEFAULT_JOB_RSS_LIMIT_MB,
    MemoryAdmissionError,
    MemoryGate,
    job_rss_limit_mb,
    task_quota_mb,
)
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools

requires_posix = pytest.mark.skipif(os.name == "nt", reason="POSIX tree")


async def _poll_until(
    predicate: Callable[[], Awaitable[bool] | bool],
    *,
    max_seconds: float = 5.0,
) -> bool:
    tick = asyncio.Event()
    try:
        async with asyncio.timeout(max_seconds):
            while True:
                res = predicate()
                if await res if inspect.isawaitable(res) else bool(res):
                    return True
                with suppress(TimeoutError):
                    await asyncio.wait_for(tick.wait(), timeout=0.02)
    except TimeoutError:
        return False


def _pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return ") Z " not in stat


def _cleanup_pids(pids: list[int]) -> None:
    for pid in pids:
        if pid <= 1:
            continue
        with suppress(OSError):
            os.killpg(pid, 9)
        with suppress(OSError):
            os.kill(pid, 9)


def _job_env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath)}


def _job_runtime(
    tmp_path: Path, ledger: NikaLedger, *, gate: MemoryGate | None = None
) -> tuple[NikaToolRuntime, LocalJobManager]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = _job_env()
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t_memory_gate",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
        )
    )
    manager = LocalJobManager(home, ledger, base_env=env, gate=gate)
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        base_env=env,
        local_jobs=manager,
        ledger=ledger,
    )
    register_local_job_tools(runtime, manager)
    return runtime, manager


def _fake_memory(
    *, total_mb: float, available_mb: float
) -> SystemMemorySnapshot:
    return SystemMemorySnapshot(
        total_mb=total_mb, available_mb=available_mb, taken_at=0.0
    )


@pytest.fixture
def isolated_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., MemoryGate]]:
    """Factory for gates with deterministic budget and no host RSS/probing."""
    created: list[MemoryGate] = []

    def _make(
        *,
        total_mb: float = 100_000.0,
        desktop_reserve_mb: float = 0.0,
        main_rss_mb: float = 0.0,
        monitor_interval_s: float = 30.0,
    ) -> MemoryGate:
        monkeypatch.setenv(
            "NIKA_DESKTOP_MEMORY_RESERVE_MB", str(desktop_reserve_mb)
        )
        monkeypatch.setattr(
            gate_mod, "main_process_rss_mb", lambda: main_rss_mb
        )
        monkeypatch.setattr(
            proc_mod,
            "system_memory_snapshot",
            lambda: _fake_memory(total_mb=total_mb, available_mb=total_mb),
        )
        gate = MemoryGate(
            total_mb_probe=lambda: total_mb,
            monitor_interval_s=monitor_interval_s,
        )
        created.append(gate)
        return gate

    yield _make
    for gate in created:
        gate.stop()


@requires_posix
async def test_concurrent_tasks_share_one_ps_scan_per_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Burst disabled so only the on-demand first snapshot path runs; N tasks
    # share coalesced scans instead of legacy 4 warmup scans per task.
    sampler = proc_mod.reset_process_sampler(
        interval_s=300.0, burst_window_s=0.0
    )
    calls: list[tuple[str, ...]] = []
    in_flight = 0
    max_in_flight = 0
    real_run_ps = proc_mod._run_ps

    def _counting_run_ps(args: object) -> list[str]:
        nonlocal in_flight, max_in_flight
        argv = tuple(str(a) for a in args)  # type: ignore[attr-defined]
        calls.append(argv)
        if argv != proc_mod._PS_TABLE_ARGS:
            return real_run_ps(argv)
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            return real_run_ps(argv)
        finally:
            in_flight -= 1

    monkeypatch.setattr(proc_mod, "_run_ps", _counting_run_ps)
    try:
        sleep_cmd = [sys.executable, "-c", "import time; time.sleep(0.5)"]
        await asyncio.gather(
            *(
                run_bounded_process(sleep_cmd, max_seconds=5.0)
                for _ in range(8)
            )
        )
        full_scans = [c for c in calls if c == proc_mod._PS_TABLE_ARGS]
        # 8 tasks x 4 legacy warmup scans would be 32; shared scans coalesce.
        assert 1 <= len(full_scans) <= 4, len(full_scans)
        assert max_in_flight == 1, "only one ps scan may run at a time"
        baseline = len(full_scans)
        for _ in range(20):
            proc_mod.process_tree_snapshot(os.getpid())
        assert [c for c in calls if c == proc_mod._PS_TABLE_ARGS] == (
            full_scans
        ), "shared snapshot readers must not trigger extra ps scans"
        assert len(full_scans) == baseline
    finally:
        sampler.stop()
        proc_mod.reset_process_sampler()


@requires_posix
async def test_first_snapshot_is_immediate_not_after_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sampler = proc_mod.reset_process_sampler(interval_s=300.0)
    scan_times: list[float] = []
    real_run_ps = proc_mod._run_ps

    def _recording_run_ps(args: object) -> list[str]:
        argv = tuple(str(a) for a in args)  # type: ignore[attr-defined]
        if argv == proc_mod._PS_TABLE_ARGS:
            scan_times.append(time.monotonic())
        return real_run_ps(argv)

    monkeypatch.setattr(proc_mod, "_run_ps", _recording_run_ps)
    real_exec = asyncio.create_subprocess_exec
    spawned_at: list[float] = []

    async def _recording_exec(*args: object, **kwargs: object) -> object:
        proc = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
        spawned_at.append(time.monotonic())
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _recording_exec)
    try:
        await run_bounded_process(
            [sys.executable, "-c", "import time; time.sleep(0.5)"],
            max_seconds=5.0,
        )
        assert scan_times and spawned_at, "no snapshot scan happened"
        first_delay = scan_times[0] - spawned_at[0]
        assert first_delay < 0.025, (
            f"first snapshot delayed {first_delay * 1000:.1f}ms after spawn; "
            "legacy warmup first-scan was 50ms"
        )
    finally:
        sampler.stop()
        proc_mod.reset_process_sampler()


def _ps_line(
    pid: int, ppid: int, pgid: int, sess: int, rss_kib: int, stat: str
) -> str:
    return (
        f"{pid} {ppid} {pgid} {sess} {rss_kib} {stat} "
        "Mon Jan 1 00:00:00 2026"
    )


class _FakeProc:
    """Minimal asyncio.subprocess.Process stand-in for tracker tests."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None


@requires_posix
async def test_first_scan_captures_escapee_before_middle_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """<50ms setsid escapee: first scan sees the PPID link, legacy 50ms misses."""
    sampler = proc_mod.reset_process_sampler(interval_s=300.0)
    root = await asyncio.create_subprocess_exec(
        "/bin/sleep",
        "60",
        start_new_session=True,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    escapee = await asyncio.create_subprocess_exec(
        "/bin/sleep",
        "60",
        start_new_session=True,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    scans: list[int] = []
    state = {"reparented": False}

    def _scripted_run_ps(args: object) -> list[str]:
        argv = tuple(str(a) for a in args)  # type: ignore[attr-defined]
        if argv != proc_mod._PS_TABLE_ARGS:
            return []
        scans.append(1)
        # First snapshots: the middle parent is still alive (ppid link exists).
        # After it exits the escapee reparents to PID 1 and is no longer
        # reachable by walking PPID children from the root.
        escapee_ppid = 1 if state["reparented"] else root.pid
        return [
            _ps_line(root.pid, 1, root.pid, root.pid, 1024, "S"),
            _ps_line(
                escapee.pid,
                escapee_ppid,
                escapee.pid,
                escapee.pid,
                1024,
                "S",
            ),
        ]

    monkeypatch.setattr(proc_mod, "_run_ps", _scripted_run_ps)
    try:
        async with proc_mod.track_descendant_pgids(
            _FakeProc(root.pid)  # type: ignore[arg-type]
        ) as tracked:
            assert scans, "first snapshot must run on context entry"
            assert escapee.pid in tracked, tracked
            state["reparented"] = True
        # Even after the escapee reparents to PID 1, its tracked PGID token
        # lets the kill path reap the whole tree.
        await asyncio.to_thread(
            proc_mod.kill_process_tree, 0, tracked_pgids=dict(tracked)
        )
        assert await _poll_until(
            lambda: not _pid_running(escapee.pid), max_seconds=2.0
        ), "tracked setsid escapee survived kill_process_tree"
    finally:
        _cleanup_pids([root.pid, escapee.pid])
        sampler.stop()
        proc_mod.reset_process_sampler()


def _build_table(
    rows: list[tuple[int, int, int, int, int, str, str]],
) -> proc_mod.ProcessTable:
    lines = [
        f"{pid} {ppid} {pgid} {sess} {rss_kib} {stat} {lstart}"
        for pid, ppid, pgid, sess, rss_kib, stat, lstart in rows
    ]
    return proc_mod._build_process_table(lines, 1.0)


def test_process_table_dedupes_shared_pids_and_indexes_pgids() -> None:
    rows = [
        (100, 1, 100, 100, 1024, "S", "Mon Jan 1 00:00:00 2026"),
        (101, 100, 100, 100, 2048, "S", "Mon Jan 1 00:00:00 2026"),
        (102, 101, 102, 102, 4096, "S", "Mon Jan 1 00:00:00 2026"),
        (103, 1, 103, 103, 512, "Z", "Mon Jan 1 00:00:00 2026"),
    ]
    table = _build_table(rows)
    assert set(table.by_pid) == {100, 101, 102, 103}
    assert table.by_pgid[100] == (100, 101)
    snap = table.tree(100)
    assert set(snap.pids) == {100, 101, 102}
    assert snap.rss_mb == pytest.approx((1024 + 2048 + 4096) / 1024.0)
    assert snap.pgid_tokens == {
        100: "Mon Jan 1 00:00:00 2026",
        102: "Mon Jan 1 00:00:00 2026",
    }
    # Overlapping extra seeds must not double-count the same PIDs.
    again = table.tree(100, extra_seeds=(100, 101, 102))
    assert again.rss_mb == pytest.approx(snap.rss_mb)
    assert table.pgid_lstart_tokens(103) == set()


@requires_posix
async def test_foreground_bash_rss_fuse_kills_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NIKA_JOB_RSS_LIMIT_MB", "128")
    monkeypatch.setattr(proc_mod, "_RSS_WATCH_POLL_SECONDS", 0.05)
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime, manager = _job_runtime(tmp_path, ledger)
    pid_file = tmp_path / "child.pid"
    child: int | None = None
    try:
        script = (
            "import pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "    start_new_session=True,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
            "chunks = []\n"
            "while True:\n"
            "    buf = bytearray(32 * 1024 * 1024)\n"
            "    for i in range(0, len(buf), 4096):\n"
            "        buf[i] = 1\n"
            "    chunks.append(buf)\n"
            "    print(f'allocated {len(chunks) * 32}MB', flush=True)\n"
            "    time.sleep(0.2)\n"
        )
        res = await runtime.invoke_direct(
            "bash",
            {
                "command": f'{sys.executable} -c "{script}"',
                "cwd": str(tmp_path),
            },
        )
        assert res.is_error, res.content
        assert "RSS exceeded limit 128 MB" in res.content, res.content
        assert pid_file.exists(), res.content
        child = int(pid_file.read_text().strip())
        assert await _poll_until(
            lambda: not _pid_running(child), max_seconds=2.0
        ), f"foreground setsid child {child} survived the RSS fuse"
    finally:
        if child is not None:
            _cleanup_pids([child])
        await manager.close()
        await ledger.close()


def test_default_rss_limit_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NIKA_JOB_RSS_LIMIT_MB", raising=False)
    monkeypatch.delenv("NIKA_JOB_MEMORY_QUOTA_MB", raising=False)
    assert DEFAULT_JOB_RSS_LIMIT_MB == 2048.0
    assert job_rss_limit_mb() == 2048.0
    assert local_jobs_mod._rss_limit_mb() == 2048.0
    assert task_quota_mb(job_rss_limit_mb()) == 1536.0
    monkeypatch.setenv("NIKA_JOB_RSS_LIMIT_MB", "512")
    assert job_rss_limit_mb() == 512.0
    assert task_quota_mb(job_rss_limit_mb()) == 512.0
    monkeypatch.setenv("NIKA_JOB_MEMORY_QUOTA_MB", "300")
    assert task_quota_mb(job_rss_limit_mb()) == 300.0
    monkeypatch.setenv("NIKA_JOB_RSS_LIMIT_MB", "not-a-number")
    assert job_rss_limit_mb() == 2048.0
    monkeypatch.setenv("NIKA_JOB_RSS_LIMIT_MB", "0")
    assert job_rss_limit_mb() is None


@requires_posix
async def test_memory_gate_fifo_admission_and_conservation(
    isolated_gate: Callable[..., MemoryGate],
) -> None:
    gate = isolated_gate(total_mb=1000.0)
    first = await gate.acquire("job_a", mb=600.0)
    assert gate.snapshot().reserved_mb == 600.0

    waiting_b = asyncio.create_task(gate.acquire("job_b", mb=600.0))
    await asyncio.sleep(0.01)
    waiting_c = asyncio.create_task(gate.acquire("job_c", mb=500.0))
    await asyncio.sleep(0.01)
    assert gate.snapshot().queued == 2

    with pytest.raises(MemoryAdmissionError) as exc_info:
        await gate.acquire("job_d", mb=600.0, wait_seconds=0.05)
    assert "memory admission denied" in str(exc_info.value)
    assert gate.snapshot().reserved_mb == 600.0
    assert gate.snapshot().queued == 2

    first.release()
    second = await asyncio.wait_for(waiting_b, timeout=1.0)
    assert second.holder_id == "job_b"
    snap = gate.snapshot()
    assert snap.reserved_mb == 600.0 and snap.holders == 1
    assert not waiting_c.done(), "500 MB cannot fit next to job_b's 600 MB"
    assert snap.queued == 1

    second.release()
    third = await asyncio.wait_for(waiting_c, timeout=1.0)
    assert third.holder_id == "job_c"
    assert gate.snapshot().reserved_mb == 500.0
    third.release()
    snap = gate.snapshot()
    assert snap.reserved_mb == 0.0 and snap.holders == 0 and snap.queued == 0
    # Quota conservation: releasing a stale lease id is a no-op.
    third.release()
    assert gate.snapshot().reserved_mb == 0.0


@requires_posix
async def test_local_job_quota_released_after_exit_and_kill(
    tmp_path: Path, isolated_gate: Callable[..., MemoryGate]
) -> None:
    gate = isolated_gate(total_mb=4096.0)
    ledger = NikaLedger(tmp_path / "nika.db")
    manager = LocalJobManager(
        tmp_path / "home", ledger, base_env=_job_env(), gate=gate
    )
    try:
        rec = await manager.start("sleep 60", cwd=str(tmp_path))
        snap = gate.snapshot()
        assert snap.holders == 1
        assert snap.reserved_mb == pytest.approx(task_quota_mb())
        await manager.kill(rec.job_id)
        await _poll_until(lambda: gate.snapshot().holders == 0)
        snap = gate.snapshot()
        assert snap.holders == 0 and snap.reserved_mb == 0.0

        done = await manager.start("echo done", cwd=str(tmp_path))
        await _poll_until(
            lambda: gate.snapshot().holders == 0, max_seconds=5.0
        )
        snap = gate.snapshot()
        assert snap.holders == 0 and snap.reserved_mb == 0.0
        assert done.job_id
    finally:
        await manager.close()
        await ledger.close()


@requires_posix
async def test_memory_gate_pauses_admission_and_kills_largest_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_gate: Callable[..., MemoryGate],
) -> None:
    monkeypatch.setenv("NIKA_JOB_RSS_LIMIT_MB", "2048")
    memory_state: dict[str, float] = {"available_mb": 100_000.0}
    gate = isolated_gate(total_mb=100_000.0, monitor_interval_s=0.05)
    monkeypatch.setattr(
        proc_mod,
        "system_memory_snapshot",
        lambda: _fake_memory(
            total_mb=100_000.0, available_mb=memory_state["available_mb"]
        ),
    )
    ledger = NikaLedger(tmp_path / "nika.db")
    manager = LocalJobManager(
        tmp_path / "home", ledger, base_env=_job_env(), gate=gate
    )
    small_id = big_id = ""
    try:
        small = await manager.start("sleep 60", cwd=str(tmp_path))
        small_id = small.job_id
        hog = (
            "import time\n"
            "chunks = []\n"
            "while True:\n"
            "    buf = bytearray(16 * 1024 * 1024)\n"
            "    for i in range(0, len(buf), 4096):\n"
            "        buf[i] = 1\n"
            "    chunks.append(buf)\n"
            "    time.sleep(0.2)\n"
        )
        big = await manager.start(
            f'{sys.executable} -c "{hog}"', cwd=str(tmp_path)
        )
        big_id = big.job_id
        assert gate.snapshot().holders == 2

        async def _big_rss() -> bool:
            snap = await proc_mod.shared_process_table()
            return snap.tree(big.pgid).rss_mb > 32.0

        assert await _poll_until(_big_rss, max_seconds=10.0)

        memory_state["available_mb"] = 1000.0  # 1% < 5% threshold
        with pytest.raises(MemoryAdmissionError) as exc_info:
            await gate.acquire("job_blocked", mb=10.0, wait_seconds=0.1)
        assert "system memory pressure" in str(exc_info.value)

        async def _big_killed() -> bool:
            rec = await manager.get(big_id)
            return rec is not None and rec.status != "running"

        assert await _poll_until(_big_killed, max_seconds=5.0)
        info = await manager.get(big_id)
        assert info is not None
        assert info.status == "memory_exceeded", info
        log_text = await asyncio.to_thread(
            lambda: Path(info.log_path).read_text(errors="replace")
        )
        assert "system memory pressure" in log_text, log_text[-400:]
        small_now = await manager.get(small_id)
        assert small_now is not None and small_now.status == "running"
        assert gate.snapshot().paused

        memory_state["available_mb"] = 90_000.0
        assert await _poll_until(
            lambda: not gate.snapshot().paused, max_seconds=3.0
        )
        lease = await gate.acquire(
            "job_after_pressure", mb=10.0, wait_seconds=1.0
        )
        lease.release()
        assert gate.snapshot().holders == 1  # only the surviving small job
    finally:
        for jid in (small_id, big_id):
            if jid:
                with suppress(Exception):
                    await manager.kill(jid)
        await manager.close()
        await ledger.close()


@requires_posix
async def test_detached_job_fails_fast_when_budget_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_gate: Callable[..., MemoryGate],
) -> None:
    monkeypatch.setenv("NIKA_MEMORY_ADMISSION_TIMEOUT_S", "0.1")
    monkeypatch.delenv("NIKA_JOB_RSS_LIMIT_MB", raising=False)
    # One 1536 MB quota fits; a second admission must fail with a clear error.
    gate = isolated_gate(total_mb=2500.0)
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime, manager = _job_runtime(tmp_path, ledger, gate=gate)
    job_id = ""
    try:
        res = await runtime.invoke_direct(
            "bash",
            {
                "command": "sleep 60",
                "cwd": str(tmp_path),
                "detach": True,
                "timeout_seconds": 30,
            },
        )
        assert not res.is_error, res.content
        job_id = str(res.structured["job_id"])  # type: ignore[index]
        res2 = await runtime.invoke_direct(
            "bash",
            {
                "command": "echo blocked",
                "cwd": str(tmp_path),
                "detach": True,
                "timeout_seconds": 30,
            },
        )
        assert res2.is_error, res2.content
        assert "memory admission denied" in res2.content, res2.content
        assert gate.snapshot().reserved_mb == pytest.approx(
            task_quota_mb()
        )
    finally:
        if job_id:
            with suppress(Exception):
                await manager.kill(job_id)
        await manager.close()
        await ledger.close()
