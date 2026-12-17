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

from nika.contracts import (
    CONSULT_FORBIDDEN_TOOLS,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.storage.db import NikaLedger
from nika.workspace.local_jobs import (
    MAX_LOCAL_JOB_LOG_BYTES,
    LocalJobManager,
    _clamp_timeout,
    register_local_job_tools,
)
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import assert_process_died, wait_for_condition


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
    ledger = NikaLedger(tmp_path / "nika.storage.db")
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
        job_id = str(res.structured["job_id"])  # type: ignore[index]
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
    ledger = NikaLedger(tmp_path / "nika.storage.db")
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
        job_id = str(res.structured["job_id"])  # type: ignore[index]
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
    ledger = NikaLedger(tmp_path / "nika.storage.db")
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
        job_id = str(res.structured["job_id"])  # type: ignore[index]
        info = await _wait_terminal(manager, job_id)
        assert info["status"] == "timeout"
        await assert_process_died(int(info["pgid"]))  # type: ignore[call-overload]
    finally:
        await manager.close()
        await ledger.close()


async def test_job_ctl_kill_terminates_running_local_job_group(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.storage.db")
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
        job_id = str(res.structured["job_id"])  # type: ignore[index]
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
    ledger = NikaLedger(tmp_path / "nika.storage.db")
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
        from nika.proc import posix_group_start_tokens

        live_tokens = posix_group_start_tokens(live.pid)
        live_token = sorted(live_tokens)[0] if live_tokens else ""
        for jid, pid, token in (
            ("job_dead", dead.pid, ""),
            ("job_live", live.pid, live_token),
        ):
            await ledger.insert_local_job(
                {
                    "job_id": jid,
                    "pgid": pid,
                    "status": "running",
                    "command": "sleep",
                    "cwd": "",
                    "created_at": utc_now(),
                    "log_path": str(home / f"{jid}.log"),
                    "started_token": token,
                }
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
        await manager.close()
        await ledger.close()


def test_job_ctl_registered_in_declared_tools_and_roles(tmp_path: Path) -> None:
    assert "job_ctl" in ALL_DECLARED_TOOLS
    assert "job_ctl" in CONSULT_FORBIDDEN_TOOLS
    ledger = NikaLedger(tmp_path / "nika.storage.db")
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
async def test_reconcile_keeps_orphan_group_alive_after_leader_exits(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "orphan.db")
    home = tmp_path / "home"
    manager = LocalJobManager(home, ledger, base_env=_job_env())
    rec = await manager.start("sleep 60 &", timeout_seconds=300)
    assert rec.started_token != "", "start() must capture group lstart token"
    pgid = rec.pgid
    try:
        proc = manager._procs[rec.job_id]
        await asyncio.wait_for(proc.wait(), 3)
        await manager.close()
        os.killpg(pgid, 0)

        restarted = LocalJobManager(home, ledger, base_env=_job_env())
        await restarted.reconcile()
        after = await restarted.get(rec.job_id)
        assert after is not None and after.status == "running"
        killed = await restarted.kill(rec.job_id)
        assert killed is not None and killed.status == "killed"
        await assert_process_died(pgid)
        await restarted.close()
    finally:
        with suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGKILL)
        await ledger.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
async def test_close_preserves_job_and_reconcile_reattaches_exit_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.workspace import local_jobs as lj_mod

    monkeypatch.setattr(lj_mod, "_ADOPTED_POLL_SECONDS", 0.05)
    ledger = NikaLedger(tmp_path / "survive.db")
    home = tmp_path / "home"
    manager = LocalJobManager(home, ledger, base_env=_job_env())
    rec = await manager.start("sleep 0.3", timeout_seconds=60)
    try:
        await manager.close()
        os.killpg(rec.pgid, 0)
        still = await manager.get(rec.job_id)
        assert still is not None and still.status == "running"

        restarted = LocalJobManager(home, ledger, base_env=_job_env())
        await restarted.reconcile()
        info = await asyncio.wait_for(
            _wait_terminal(restarted, rec.job_id), 5
        )
        assert info["status"] == "exited"
        await restarted.close()
    finally:
        with suppress(ProcessLookupError):
            os.killpg(rec.pgid, signal.SIGKILL)
        await ledger.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
async def test_reconcile_timeout_and_kill_guards_recycled_pgid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.workspace import local_jobs as lj_mod

    monkeypatch.setattr(lj_mod, "_ADOPTED_POLL_SECONDS", 0.05)
    ledger = NikaLedger(tmp_path / "guard.db")
    home = tmp_path / "home"
    home.mkdir()
    manager = LocalJobManager(home, ledger, base_env=_job_env())
    rec = await manager.start("sleep 30", timeout_seconds=0.4)
    bystander = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        start_new_session=True,
    )
    try:
        await manager.close()
        await ledger._run_write(
            lambda conn: conn.execute(
                "INSERT INTO local_jobs (job_id, pgid, status, command, cwd, "
                "created_at, log_path, started_token) "
                "VALUES ('job_recycled', ?, 'running', 'x', '', ?, ?, ?)",
                (
                    bystander.pid,
                    utc_now(),
                    str(home / "job_recycled.log"),
                    "Thu Jan  1 00:00:00 1970",
                ),
            )
        )
        restarted = LocalJobManager(home, ledger, base_env=_job_env())
        await restarted.reconcile()
        recycled = await restarted.get("job_recycled")
        assert recycled is not None and recycled.status != "running"
        await restarted.kill("job_recycled")
        os.killpg(bystander.pid, 0)

        info = await asyncio.wait_for(_wait_terminal(restarted, rec.job_id), 5)
        assert info["status"] == "timeout"
        await assert_process_died(rec.pgid)
        await restarted.close()
    finally:
        with suppress(ProcessLookupError):
            os.killpg(rec.pgid, signal.SIGKILL)
        with suppress(ProcessLookupError):
            os.killpg(bystander.pid, signal.SIGKILL)
        await bystander.wait()
        await ledger.close()


async def test_running_log_is_capped_when_reading_tail(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "logcap.db")
    manager = LocalJobManager(tmp_path / "home", ledger, base_env=_job_env())
    rec = await manager.start("sleep 5", timeout_seconds=30)
    try:
        log_path = Path(rec.log_path)
        await asyncio.to_thread(
            log_path.write_bytes,
            b"x" * (3 * MAX_LOCAL_JOB_LOG_BYTES) + b"\nEND\n",
        )
        tail = await manager.tail_log(rec.job_id, 5)
        assert tail is not None and "END" in tail
        size = (await asyncio.to_thread(log_path.stat)).st_size
        assert size <= MAX_LOCAL_JOB_LOG_BYTES
    finally:
        await manager.kill(rec.job_id)
        await manager.close()
        await ledger.close()


async def test_bash_detach_records_thread_key_from_task_context(
    tmp_path: Path,
) -> None:
    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget

    ledger = NikaLedger(tmp_path / "job_tk.db")
    runtime, manager = _job_runtime(tmp_path, ledger)
    runtime.plan_ledger = ledger
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_job_tk",
                "web",
                "web:job_card",
                "run server",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        runtime.bind_session(
            SessionIdentity(
                session_id="s_job_tk",
                task_id=dec.task.task_id,
                specialist=SpecialistId.CODER,
                kind=TaskKind.DISPATCH,
            )
        )
        res = await runtime.invoke_direct(
            "bash",
            {"command": "sleep 30", "detach": True},
            session_id="s_job_tk",
        )
        assert not res.is_error, res.content
        job_id = str(res.structured["job_id"]) if res.structured else ""
        row = await ledger.get_local_job(job_id)
        assert row is not None and row["thread_key"] == "web:job_card"
        info = await manager.get(job_id)
        assert info is not None and info.thread_key == "web:job_card"
        assert info.to_dict()["thread_key"] == "web:job_card"
    finally:
        for row in await ledger.list_running_local_jobs():
            await manager.kill(str(row["job_id"]))
        await manager.close()
        await ledger.close()
