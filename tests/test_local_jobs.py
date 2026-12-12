"""Local detached bash jobs and job_ctl regression tests."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path

import pytest
from nextloop import utc_now
from support import assert_process_died, wait_for_condition

from nika.contracts import (
    CONSULT_FORBIDDEN_TOOLS,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.db import NikaLedger
from nika.local_jobs import (
    MAX_LOCAL_JOB_LOG_BYTES,
    LocalJobManager,
    _clamp_timeout,
    register_local_job_tools,
)
from nika.tools import NikaToolRuntime
from nika.workspace import WorkspaceMount, register_workspace_tools


def _job_env() -> dict[str, str]:
    return {"PATH": os.defpath}


def _job_runtime(
    tmp_path: Path, ledger: NikaLedger
) -> tuple[NikaToolRuntime, LocalJobManager]:
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t_jobs",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
        )
    )
    manager = LocalJobManager(tmp_path / "home", ledger, base_env=_job_env())
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        base_env=_job_env(),
        local_jobs=manager,
    )
    register_local_job_tools(runtime, manager)
    return runtime, manager


async def _wait_terminal(
    manager: LocalJobManager, job_id: str
) -> dict[str, object]:
    async def _done() -> bool:
        rec = await manager.get(job_id)
        return rec is not None and rec.status != "running"

    await wait_for_condition(_done)
    rec = await manager.get(job_id)
    assert rec is not None
    return {
        "job_id": rec.job_id,
        "pgid": rec.pgid,
        "status": rec.status,
        "exit_code": rec.exit_code,
        "log_path": rec.log_path,
    }


async def test_local_detach_runs_and_job_ctl_reads_status_and_logs(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime, manager = _job_runtime(tmp_path, ledger)
    try:
        res = await runtime.invoke_direct(
            "bash",
            {
                "command": "printf 'out-line\\n'; "
                "printf 'err-line\\n' >&2; exit 3",
                "cwd": str(tmp_path),
                "detach": True,
            },
        )
        assert not res.is_error, res.content
        job_id = str(res.structured["job_id"])
        info = await _wait_terminal(manager, job_id)
        assert info["status"] == "exited"
        assert info["exit_code"] == 3
        log_path = tmp_path / "home" / "jobs" / f"{job_id}.log"
        assert log_path.is_file()

        status_res = await runtime.invoke_direct(
            "job_ctl", {"action": "status", "job_id": job_id}
        )
        logs_res = await runtime.invoke_direct(
            "job_ctl", {"action": "logs", "job_id": job_id, "tail_lines": 10}
        )
        assert not status_res.is_error
        payload = json.loads(status_res.content)
        assert payload["job_id"] == job_id
        assert payload["status"] == "exited"
        assert payload["exit_code"] == 3
        assert not logs_res.is_error
        assert "out-line" in logs_res.content
        assert "err-line" in logs_res.content
    finally:
        await manager.close()
        await ledger.close()


async def test_local_detach_large_output_trims_log_without_pipe_deadlock(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime, manager = _job_runtime(tmp_path, ledger)
    try:
        script = (
            "import sys; sys.stdout.write('x' * (2 * 1024 * 1024)); "
            "sys.stdout.write('\\nTAIL_MARKER\\n')"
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
        job_id = str(res.structured["job_id"])
        info = await asyncio.wait_for(_wait_terminal(manager, job_id), 15)
        assert info["status"] == "exited"
        assert info["exit_code"] == 0
        log_path = Path(str(info["log_path"]))
        raw = await asyncio.to_thread(log_path.read_bytes)
        assert len(raw) <= MAX_LOCAL_JOB_LOG_BYTES
        assert b"TAIL_MARKER" in raw
    finally:
        await manager.close()
        await ledger.close()


async def test_local_detach_timeout_kills_entire_process_group(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime, manager = _job_runtime(tmp_path, ledger)
    try:
        res = await runtime.invoke_direct(
            "bash",
            {
                "command": "sleep 30 & wait",
                "cwd": str(tmp_path),
                "detach": True,
                "timeout_seconds": 0.2,
            },
        )
        assert not res.is_error, res.content
        job_id = str(res.structured["job_id"])
        info = await _wait_terminal(manager, job_id)
        assert info["status"] == "timeout"
        await assert_process_died(int(info["pgid"]))
    finally:
        await manager.close()
        await ledger.close()


async def test_job_ctl_kill_terminates_running_local_job_group(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime, manager = _job_runtime(tmp_path, ledger)
    try:
        res = await runtime.invoke_direct(
            "bash",
            {
                "command": "sleep 30 & wait",
                "cwd": str(tmp_path),
                "detach": True,
            },
        )
        assert not res.is_error, res.content
        job_id = str(res.structured["job_id"])
        killed = await runtime.invoke_direct(
            "job_ctl", {"action": "kill", "job_id": job_id}
        )
        assert not killed.is_error
        payload = json.loads(killed.content)
        assert payload["status"] == "killed"
        await assert_process_died(int(payload["pgid"]))
        missing = await runtime.invoke_direct(
            "job_ctl", {"action": "status", "job_id": "job_missing"}
        )
        assert missing.is_error
    finally:
        await manager.close()
        await ledger.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group reconcile")
async def test_local_jobs_reconcile_marks_dead_pgid_and_kills_survivor(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    home = tmp_path / "home"
    home.mkdir()
    dead = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "pass", start_new_session=True
    )
    await dead.wait()
    live = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        start_new_session=True,
    )
    try:
        for jid, pid in (("job_dead", dead.pid), ("job_live", live.pid)):
            await ledger._run_write(
                lambda conn, jid=jid, pid=pid: conn.execute(
                    "INSERT INTO local_jobs (job_id, pgid, status, command, "
                    "cwd, created_at, log_path) "
                    "VALUES (?, ?, 'running', 'sleep', '', ?, ?)",
                    (jid, pid, utc_now(), str(home / f"{jid}.log")),
                )
            )
        manager = LocalJobManager(home, ledger, base_env=_job_env())
        await manager.reconcile()
        stale = await manager.get("job_dead")
        survivor = await manager.get("job_live")
        assert stale is not None and stale.status != "running"
        assert survivor is not None and survivor.status == "running"
        killed = await manager.kill("job_live")
        assert killed is not None and killed.status == "killed"
        await assert_process_died(live.pid)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(live.pid, signal.SIGKILL)
        await live.wait()
        await ledger.close()


def test_job_ctl_registered_in_declared_tools_and_roles(tmp_path: Path) -> None:
    assert "job_ctl" in ALL_DECLARED_TOOLS
    assert "job_ctl" in CONSULT_FORBIDDEN_TOOLS
    ledger = NikaLedger(tmp_path / "nika.db")
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="s_main",
            task_id="t_main",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
        )
    )
    manager = LocalJobManager(tmp_path / "home", ledger, base_env=_job_env())
    register_local_job_tools(runtime, manager)
    ident = runtime.get_identity("s_main")
    assert ident is not None
    names = runtime.effective_tools(ident, frozenset())
    assert "job_ctl" in names


def test_local_job_timeout_defaults_and_caps() -> None:
    assert _clamp_timeout(None) == 3600.0
    assert _clamp_timeout(0) is None
    assert _clamp_timeout(999_999) == 86400.0
    assert _clamp_timeout(-5) == 0.1
