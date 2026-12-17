"""Regression tests for process-tree reaping, foreground orphan cleanup, and RSS watchdog."""

from __future__ import annotations

import asyncio
import inspect
import os
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

import pytest

from nika.contracts import (
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.proc import run_bounded_process
from nika.storage.db import NikaLedger
from nika.workspace.job_ctl import register_local_job_tools
from nika.workspace.local_jobs import LocalJobManager
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools


def _job_env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath)}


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
                ok = await res if inspect.isawaitable(res) else bool(res)
                if ok:
                    return True
                with suppress(TimeoutError):
                    await asyncio.wait_for(tick.wait(), timeout=0.05)
    except TimeoutError:
        return False


def _ps_field(pid: int, field: str) -> str:
    out = subprocess.run(
        ["ps", "-o", f"{field}=", "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    ).stdout
    return " ".join(out.split())


def _pid_running(pid: int) -> bool:
    stat = _ps_field(pid, "stat")
    return bool(stat) and not stat.startswith("Z")


async def _wait_dead(pid: int, *, max_seconds: float = 3.0) -> bool:
    return await _poll_until(
        lambda: not _pid_running(pid), max_seconds=max_seconds
    )


async def _read_pid_file(pid_file: Path) -> int | None:
    if not await _poll_until(lambda: os.path.exists(pid_file)):
        return None
    text = await asyncio.to_thread(pid_file.read_text)
    return int(text.strip().split()[0])


def _cleanup_pids(pids: list[int]) -> None:
    for pid in pids:
        if pid <= 1:
            continue
        with suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
        with suppress(OSError):
            os.kill(pid, signal.SIGKILL)


async def _spawn_tree_with_setsid_child(
    pid_file: Path,
) -> tuple[asyncio.subprocess.Process, int]:
    script = (
        "import subprocess, sys, time, pathlib\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    start_new_session=True,\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    tracked = [proc.pid]
    try:
        child_pid = await _read_pid_file(pid_file)
        assert child_pid is not None, "child pid file not created"
        tracked.append(child_pid)
        assert _pid_running(proc.pid)
        assert _pid_running(child_pid)
        assert os.getpgid(child_pid) == child_pid != os.getpgid(proc.pid)
        return proc, child_pid
    except BaseException:
        _cleanup_pids(tracked)
        await proc.wait()
        raise


def _job_runtime(
    tmp_path: Path, ledger: NikaLedger
) -> tuple[NikaToolRuntime, LocalJobManager]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = _job_env()
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t_reaper",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
        )
    )
    manager = LocalJobManager(home, ledger, base_env=env)
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        base_env=env,
        local_jobs=manager,
        ledger=ledger,
    )
    register_local_job_tools(runtime, manager)
    return runtime, manager


@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
async def test_bounded_process_timeout_kills_setsid_grandchild(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import os, pathlib, subprocess, sys, time\n"
        "gc = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    start_new_session=True,\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(\n"
        "    f'{gc.pid} {os.getsid(gc.pid)}'\n"
        ")\n"
        "time.sleep(60)\n"
    )
    gc_pid: int | None = None
    try:
        result = await run_bounded_process(
            [sys.executable, "-c", script],
            max_seconds=0.5,
        )
        assert result.timed_out
        raw = (await asyncio.to_thread(pid_file.read_text)).strip().split()
        gc_pid = int(raw[0])
        assert int(raw[1]) == gc_pid, "grandchild must escape session"
        assert await _wait_dead(gc_pid), (
            f"setsid grandchild {gc_pid} survived parent timeout"
        )
    finally:
        if gc_pid is not None:
            _cleanup_pids([gc_pid])


@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
async def test_reconcile_reaps_foreground_orphans_and_adopts_detached(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    home = tmp_path / "home"
    home.mkdir()
    tracked: list[int] = []
    procs: list[asyncio.subprocess.Process] = []
    manager = LocalJobManager(home, ledger, base_env=_job_env())
    try:
        fg_proc, fg_child = await _spawn_tree_with_setsid_child(
            tmp_path / "fg_child.pid"
        )
        det_proc, det_child = await _spawn_tree_with_setsid_child(
            tmp_path / "det_child.pid"
        )
        bystander, bystander_child = await _spawn_tree_with_setsid_child(
            tmp_path / "bystander_child.pid"
        )
        procs.extend([fg_proc, det_proc, bystander])
        tracked.extend(
            [
                fg_proc.pid,
                fg_child,
                det_proc.pid,
                det_child,
                bystander.pid,
                bystander_child,
            ]
        )

        for jid, pid, kind, token in (
            (
                "job_fg",
                fg_proc.pid,
                "foreground",
                _ps_field(fg_proc.pid, "lstart"),
            ),
            (
                "job_det",
                det_proc.pid,
                "detached",
                _ps_field(det_proc.pid, "lstart"),
            ),
            (
                "job_fg_reused",
                bystander.pid,
                "foreground",
                "bogus-start-token",
            ),
        ):
            await ledger.insert_local_job(
                {
                    "job_id": jid,
                    "pgid": pid,
                    "status": "running",
                    "command": "sleep 60",
                    "cwd": str(tmp_path),
                    "log_path": str(home / f"{jid}.log"),
                    "exit_code": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "exited_at": None,
                    "started_token": token,
                    "timeout_seconds": None,
                    "thread_key": "",
                    "kind": kind,
                }
            )

        await manager.reconcile()

        fg_after = await manager.get("job_fg")
        det_after = await manager.get("job_det")
        reused_after = await manager.get("job_fg_reused")

        assert fg_after is not None and fg_after.status in ("reaped", "killed")
        assert await _wait_dead(fg_proc.pid), "foreground leader still alive"
        assert await _wait_dead(fg_child), (
            "foreground escaped child still alive"
        )

        assert det_after is not None and det_after.status == "running"
        assert _pid_running(det_proc.pid), "detached job must stay alive"
        assert _pid_running(det_child), "detached job child must stay alive"

        assert reused_after is not None and reused_after.status != "running"
        assert _pid_running(bystander.pid), (
            "PID-reused bystander must not be killed"
        )
        assert _pid_running(bystander_child)
    finally:
        _cleanup_pids(tracked)
        for proc in procs:
            with suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        await manager.close()
        await ledger.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
async def test_background_job_memory_watchdog_kills_rss_hog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NIKA_JOB_RSS_LIMIT_MB", "256")
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime, manager = _job_runtime(tmp_path, ledger)
    job_id = ""
    try:
        script = (
            "import time\n"
            "chunks = []\n"
            "while True:\n"
            "    buf = bytearray(64 * 1024 * 1024)\n"
            "    for i in range(0, len(buf), 4096):\n"
            "        buf[i] = 1\n"
            "    chunks.append(buf)\n"
            "    print(f'allocated {len(chunks) * 64}MB', flush=True)\n"
            "    time.sleep(0.5)\n"
        )
        res = await runtime.invoke_direct(
            "bash",
            {
                "command": f'{sys.executable} -c "{script}"',
                "cwd": str(tmp_path),
                "detach": True,
            },
        )
        assert not res.is_error, res.content
        job_id = str(res.structured["job_id"])  # type: ignore[index]

        async def _finished() -> bool:
            cur = await manager.get(job_id)
            return cur is not None and cur.status != "running"

        await _poll_until(_finished, max_seconds=10.0)
        info = await manager.get(job_id)
        assert info is not None
        log_path = Path(info.log_path)
        tail = await asyncio.to_thread(
            lambda: log_path.read_text(errors="replace")[-400:]
        )
        assert info.status == "memory_exceeded", (
            f"expected memory_exceeded, got {info.status}; log={tail}"
        )
        log_res = await runtime.invoke_direct(
            "job_ctl", {"action": "logs", "job_id": job_id, "tail_lines": 20}
        )
        assert (
            "Job killed: process tree RSS exceeded limit 256 MB"
            in log_res.content
        )
        assert await _wait_dead(info.pgid)
    finally:
        if job_id:
            info = await manager.get(job_id)
            if info is not None:
                _cleanup_pids([info.pgid])
            await manager.kill(job_id)
        await manager.close()
        await ledger.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
async def test_sync_bash_registers_foreground_job_and_marks_terminal(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime, manager = _job_runtime(tmp_path, ledger)
    try:
        res = await runtime.invoke_direct(
            "bash",
            {"command": "echo fg_ok", "cwd": str(tmp_path)},
        )
        assert not res.is_error, res.content
        assert "fg_ok" in res.content
        rows = await ledger._read_fast(
            lambda conn: tuple(
                dict(r)
                for r in conn.execute(
                    "SELECT job_id, status, exit_code, kind FROM local_jobs"
                ).fetchall()
            )
        )
        fg_rows = [r for r in rows if str(r["job_id"]).startswith("fg-")]
        assert len(fg_rows) == 1, rows
        assert fg_rows[0]["status"] == "exited"
        assert fg_rows[0]["exit_code"] == 0
        assert fg_rows[0]["kind"] == "foreground"
    finally:
        await manager.close()
        await ledger.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
@pytest.mark.parametrize("mode", ["timeout", "kill"])
@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
async def test_detached_job_stop_kills_setsid_grandchild(
    tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.workspace import local_jobs as lj_mod

    monkeypatch.setattr(lj_mod, "_ADOPTED_POLL_SECONDS", 0.05)
    ledger = NikaLedger(tmp_path / "nika.db")
    home = tmp_path / "home"
    home.mkdir()
    manager = LocalJobManager(home, ledger, base_env=_job_env())
    pid_file = tmp_path / "detached_gc.pid"
    tracked: list[int] = []
    try:
        script = (
            "import pathlib, subprocess, sys, time\n"
            "gc = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "    start_new_session=True,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(gc.pid))\n"
            "time.sleep(60)\n"
        )
        rec = await manager.start(
            f'{sys.executable} -c "{script}"',
            cwd=str(tmp_path),
            timeout_seconds=0.3 if mode == "timeout" else 60,
        )
        tracked.append(rec.pgid)
        gc_pid = await _read_pid_file(pid_file)
        assert gc_pid is not None
        tracked.append(gc_pid)

        async def _finished() -> bool:
            cur = await manager.get(rec.job_id)
            return cur is not None and cur.status != "running"

        if mode == "kill":
            await manager.kill(rec.job_id)
        else:
            await _poll_until(_finished)
        info = await manager.get(rec.job_id)
        assert info is not None and info.status == (
            "timeout" if mode == "timeout" else "killed"
        )
        assert await _wait_dead(gc_pid), f"setsid grandchild survived {mode}"
    finally:
        _cleanup_pids(tracked)
        await manager.close()
        await ledger.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
async def test_legacy_local_jobs_table_migrates_kind_column(
    tmp_path: Path,
) -> None:
    import sqlite3

    db_file = tmp_path / "legacy.db"
    raw = sqlite3.connect(db_file)
    raw.execute(
        "CREATE TABLE local_jobs ("
        "job_id TEXT PRIMARY KEY, pgid INTEGER NOT NULL, "
        "status TEXT NOT NULL, command TEXT NOT NULL, cwd TEXT NOT NULL, "
        "created_at TEXT NOT NULL, exited_at TEXT, exit_code INTEGER, "
        "log_path TEXT NOT NULL, started_token TEXT NOT NULL DEFAULT '', "
        "timeout_seconds REAL, thread_key TEXT NOT NULL DEFAULT '')"
    )
    raw.execute(
        "INSERT INTO local_jobs (job_id, pgid, status, command, cwd, "
        "created_at, log_path) VALUES ('old_job', 999999, 'running', "
        "'sleep', '', '2026-01-01T00:00:00+00:00', '')"
    )
    raw.commit()
    raw.close()

    ledger = NikaLedger(db_file)
    try:
        rows = await ledger._read_fast(
            lambda conn: conn.execute(
                "SELECT job_id, kind FROM local_jobs"
            ).fetchall()
        )
        assert [(r[0], r[1]) for r in rows] == [("old_job", "detached")]
    finally:
        await ledger.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
@pytest.mark.parametrize("limit", ["0", "-10"])
@pytest.mark.skipif(os.name == "nt", reason="POSIX process tree")
def test_rss_limit_zero_or_negative_disables_watchdog(
    monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    from nika.workspace.local_jobs import _rss_limit_mb

    monkeypatch.setenv("NIKA_JOB_RSS_LIMIT_MB", limit)
    assert _rss_limit_mb() is None
