"""Local detached bash jobs: process-group supervision and lifecycle."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from nextloop import utc_now

from nika.proc import (
    kill_and_reap_group,
    kill_process_tree,
    process_tree_rss_mb,
)
from nika.storage.db import NikaLedger

from .job_ctl import (
    JOB_CTL_ACTION_SCHEMA as JOB_CTL_ACTION_SCHEMA,
)
from .job_ctl import (
    JOB_CTL_SPEC as JOB_CTL_SPEC,
)
from .job_ctl import (
    MAX_LOCAL_JOB_LOG_BYTES as MAX_LOCAL_JOB_LOG_BYTES,
)
from .job_ctl import (
    cap_running_log,
    read_log_tail,
    trim_log,
)
from .job_ctl import register_local_job_tools as register_local_job_tools
from .workspace import _sanitize_env

DEFAULT_LOCAL_JOB_TIMEOUT = 3600
MAX_LOCAL_JOB_TIMEOUT = 86400
DEFAULT_JOB_RSS_LIMIT_MB = 8192.0
_ADOPTED_POLL_SECONDS = 2.0


@dataclass(frozen=True)
class LocalJobRecord:
    """Persisted state of one local job (detached or foreground)."""

    job_id: str
    pgid: int
    status: str
    command: str
    cwd: str
    created_at: str
    exited_at: str | None
    exit_code: int | None
    log_path: str
    started_token: str = ""
    timeout_seconds: float | None = None
    thread_key: str = ""
    kind: str = "detached"

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "pgid": self.pgid,
            "status": self.status,
            "command": self.command,
            "cwd": self.cwd,
            "created_at": self.created_at,
            "exited_at": self.exited_at,
            "exit_code": self.exit_code,
            "log_path": self.log_path,
            "started_token": self.started_token,
            "timeout_seconds": self.timeout_seconds,
            "thread_key": self.thread_key,
            "kind": self.kind,
        }


def _row_to_job(row: Mapping[str, Any]) -> LocalJobRecord:
    return LocalJobRecord(
        job_id=str(row["job_id"]),
        pgid=int(row["pgid"]),
        status=str(row["status"]),
        command=str(row["command"]),
        cwd=str(row["cwd"]),
        created_at=str(row["created_at"]),
        exited_at=str(row["exited_at"])
        if row["exited_at"] is not None
        else None,
        exit_code=int(row["exit_code"])
        if row["exit_code"] is not None
        else None,
        log_path=str(row["log_path"]),
        started_token=str(row.get("started_token") or ""),
        timeout_seconds=(
            float(row["timeout_seconds"])
            if row.get("timeout_seconds") is not None
            else None
        ),
        thread_key=str(row.get("thread_key") or ""),
        kind=str(row.get("kind") or "detached"),
    )


def _clamp_timeout(value: float | None) -> float | None:
    if value is None:
        return float(DEFAULT_LOCAL_JOB_TIMEOUT)
    if value == 0:
        return None
    return max(0.1, min(float(value), float(MAX_LOCAL_JOB_TIMEOUT)))


def _ps_lines(args: list[str]) -> list[str]:
    if os.name == "nt":
        return []
    try:
        proc = subprocess.run(
            ["ps", *args],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return proc.stdout.splitlines()


def _group_start_tokens(pgid: int) -> set[str]:
    """Return ps lstart tokens for processes in pgid (scoped, never ps -ax)."""
    pid = str(pgid)
    raw = _ps_lines(["-o", "lstart=", "-p", pid])
    leader = {ln.strip() for ln in raw if ln.strip()}
    if leader:
        return leader
    flag = "-g" if sys.platform == "darwin" else "--pgid"
    group = _ps_lines([flag, pid, "-o", "lstart="])
    return {ln.strip() for ln in group if ln.strip()}


def _group_alive(pgid: int, started_token: str) -> bool:
    """True if the process group still exists and matches its start token."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if started_token:
        tokens = _group_start_tokens(pgid)
        if tokens:
            return started_token in tokens
    return True


def _job_deadline(rec: LocalJobRecord) -> float | None:
    if rec.timeout_seconds is None:
        return None
    created = datetime.fromisoformat(rec.created_at.replace("Z", "+00:00"))
    return created.timestamp() + rec.timeout_seconds


def _rss_limit_mb() -> float | None:
    """Return NIKA_JOB_RSS_LIMIT_MB in MiB, or None when disabled (<= 0)."""
    raw = os.environ.get("NIKA_JOB_RSS_LIMIT_MB", "").strip()
    if not raw:
        return DEFAULT_JOB_RSS_LIMIT_MB
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_JOB_RSS_LIMIT_MB
    return value if value > 0 else None


def _kill_tree_and_group(pgid: int) -> None:
    if os.name == "nt":
        return
    kill_process_tree(pgid)
    with suppress(OSError):
        os.killpg(pgid, signal.SIGKILL)


def _append_log_note(path: Path, note: str) -> None:
    if not str(path):
        return
    with suppress(OSError), path.open("ab") as fp:
        fp.write(note.encode("utf-8", errors="replace"))


def _next_poll(deadline: float | None) -> float:
    if deadline is None:
        return _ADOPTED_POLL_SECONDS
    return min(_ADOPTED_POLL_SECONDS, max(0.0, deadline - time.time()))


async def _rss_breach_mb(pgid: int) -> float | None:
    limit_mb = _rss_limit_mb()
    if limit_mb is None or os.name == "nt":
        return None
    rss_mb = await asyncio.to_thread(process_tree_rss_mb, pgid)
    return rss_mb if rss_mb > limit_mb else None


async def _wait_tick(
    wait_task: asyncio.Task[int] | None, poll: float
) -> bool:
    if wait_task is None:
        await asyncio.sleep(poll)
        return False
    done, _ = await asyncio.wait({wait_task}, timeout=poll)
    return bool(done)


class LocalJobManager:
    """Supervise detached local process groups with file-backed output."""

    def __init__(
        self,
        home_dir: Path,
        ledger: NikaLedger,
        *,
        base_env: Mapping[str, str],
    ) -> None:
        self._jobs_dir = home_dir.expanduser() / "jobs"
        self._ledger = ledger
        self._env = _sanitize_env(base_env)
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._waiters: dict[str, asyncio.Task[None]] = {}
        self._killed: set[str] = set()
        self._closed = False

    def _on_waiter_done(
        self, job_id: str
    ) -> Callable[[asyncio.Task[None]], None]:
        def _done(_: asyncio.Task[None]) -> None:
            self._waiters.pop(job_id, None)

        return _done

    async def start(
        self,
        command: str,
        *,
        cwd: str = "",
        timeout_seconds: float | None = None,
        thread_key: str = "",
    ) -> LocalJobRecord:
        """Spawn a detached shell command in its own process group."""
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        log_path = self._jobs_dir / f"{job_id}.log"
        with log_path.open("ab", buffering=0) as log_fp:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=cwd or None,
                env=self._env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_fp,
                stderr=log_fp,
                start_new_session=True,
            )
        max_seconds = _clamp_timeout(timeout_seconds)
        tokens = await asyncio.to_thread(_group_start_tokens, proc.pid)
        record = LocalJobRecord(
            job_id=job_id,
            pgid=proc.pid,
            status="running",
            command=command,
            cwd=cwd,
            created_at=utc_now(),
            exited_at=None,
            exit_code=None,
            log_path=str(log_path),
            started_token=sorted(tokens)[0] if tokens else "",
            timeout_seconds=max_seconds,
            thread_key=thread_key,
        )
        await self._ledger.insert_local_job(record.to_dict())
        self._procs[job_id] = proc
        waiter = asyncio.create_task(self._watch(proc, record))
        self._waiters[job_id] = waiter
        waiter.add_done_callback(self._on_waiter_done(job_id))
        return record

    async def _poll_once(
        self,
        rec: LocalJobRecord,
        deadline: float | None,
        wait_task: asyncio.Task[int] | None,
    ) -> tuple[str, float] | None:
        if wait_task is None and not await asyncio.to_thread(
            _group_alive, rec.pgid, rec.started_token
        ):
            return "exited", 0.0
        if deadline is not None and time.time() >= deadline:
            return "timeout", 0.0
        rss_mb = await _rss_breach_mb(rec.pgid)
        if rss_mb is not None:
            return "memory_exceeded", rss_mb
        if wait_task is None and rec.log_path:
            cap_running_log(Path(rec.log_path))
        return None

    async def _supervise(
        self,
        rec: LocalJobRecord,
        *,
        proc: asyncio.subprocess.Process | None = None,
    ) -> tuple[str, float]:
        """Poll for exit, deadline, or RSS breach; return (status, rss_mb)."""
        deadline = _job_deadline(rec)
        wait_task = (
            asyncio.create_task(proc.wait()) if proc is not None else None
        )
        try:
            while True:
                outcome = await self._poll_once(rec, deadline, wait_task)
                if outcome is not None:
                    return outcome
                if await _wait_tick(wait_task, _next_poll(deadline)):
                    return "exited", 0.0
        finally:
            if wait_task is not None and not wait_task.done():
                wait_task.cancel()
                await asyncio.gather(wait_task, return_exceptions=True)

    def _record_rss_kill(self, rec: LocalJobRecord, rss_mb: float) -> None:
        limit_mb = _rss_limit_mb() or DEFAULT_JOB_RSS_LIMIT_MB
        _append_log_note(
            Path(rec.log_path),
            f"\nJob killed: process tree RSS exceeded limit {limit_mb:g} MB "
            f"(observed {rss_mb:.1f} MB)\n",
        )

    async def _watch(
        self,
        proc: asyncio.subprocess.Process,
        rec: LocalJobRecord,
    ) -> None:
        job_id = rec.job_id
        status = "exited"
        rss_mb = 0.0
        try:
            status, rss_mb = await self._supervise(rec, proc=proc)
            if status in ("timeout", "memory_exceeded"):
                await asyncio.to_thread(_kill_tree_and_group, proc.pid)
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
        finally:
            self._procs.pop(job_id, None)
        if job_id in self._killed:
            self._killed.discard(job_id)
            status = "killed"
        if self._closed:
            return
        if status == "memory_exceeded":
            self._record_rss_kill(rec, rss_mb)
        if status == "exited":
            alive = await asyncio.to_thread(
                _group_alive, proc.pid, rec.started_token
            )
            if alive:
                await self._watch_adopted(rec, leader_exit_code=proc.returncode)
                return
        trim_log(Path(rec.log_path))
        await self._ledger.finish_local_job(
            job_id,
            status=status,
            exited_at=utc_now(),
            exit_code=proc.returncode,
        )

    async def get(self, job_id: str) -> LocalJobRecord | None:
        row = await self._ledger.get_local_job(job_id)
        return _row_to_job(row) if row is not None else None

    async def tail_log(self, job_id: str, tail_lines: int = 100) -> str | None:
        rec = await self.get(job_id)
        if rec is None:
            return None
        path = Path(rec.log_path)
        await asyncio.to_thread(cap_running_log, path)
        return await asyncio.to_thread(read_log_tail, path, tail_lines)

    async def kill(self, job_id: str) -> LocalJobRecord | None:
        rec = await self.get(job_id)
        if rec is None or rec.status != "running":
            return rec
        proc = self._procs.get(job_id)
        if proc is not None:
            self._killed.add(job_id)
            if os.name == "nt":
                await kill_and_reap_group(proc)
            else:
                await asyncio.to_thread(_kill_tree_and_group, proc.pid)
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            waiter = self._waiters.get(job_id)
            if waiter is not None:
                await asyncio.shield(waiter)
        else:
            alive = await asyncio.to_thread(
                _group_alive, rec.pgid, rec.started_token
            )
            if alive:
                await asyncio.to_thread(_kill_tree_and_group, rec.pgid)
            trim_log(Path(rec.log_path))
            await self._ledger.finish_local_job(
                job_id, status="killed", exited_at=utc_now(), exit_code=-9
            )
            adopted = self._waiters.pop(job_id, None)
            if adopted is not None:
                adopted.cancel()
                await asyncio.gather(adopted, return_exceptions=True)
        return await self.get(job_id)

    async def register_foreground(
        self,
        job_id: str,
        proc: asyncio.subprocess.Process,
        *,
        command: str,
        cwd: str = "",
        thread_key: str = "",
    ) -> None:
        """Record a sync bash process so a restarted daemon can reap orphans."""
        tokens = await asyncio.to_thread(_group_start_tokens, proc.pid)
        await self._ledger.insert_local_job(
            {
                "job_id": job_id,
                "pgid": proc.pid,
                "status": "running",
                "command": command,
                "cwd": cwd,
                "created_at": utc_now(),
                "exited_at": None,
                "exit_code": None,
                "log_path": "",
                "started_token": sorted(tokens)[0] if tokens else "",
                "timeout_seconds": None,
                "thread_key": thread_key,
                "kind": "foreground",
            }
        )

    async def finish_foreground(
        self, job_id: str, *, status: str, exit_code: int | None
    ) -> None:
        await self._ledger.finish_local_job(
            job_id, status=status, exited_at=utc_now(), exit_code=exit_code
        )

    async def _reap_foreground(self, rec: LocalJobRecord) -> None:
        if os.name == "nt":
            await self._ledger.finish_local_job(
                rec.job_id,
                status="exited",
                exited_at=utc_now(),
                exit_code=None,
            )
            return
        alive = await asyncio.to_thread(
            _group_alive, rec.pgid, rec.started_token
        )
        if alive:
            await asyncio.to_thread(_kill_tree_and_group, rec.pgid)
            status = "reaped"
        else:
            status = "lost"
        await self._ledger.finish_local_job(
            rec.job_id,
            status=status,
            exited_at=utc_now(),
            exit_code=-9 if status == "reaped" else None,
        )

    async def reconcile(self) -> None:
        """Reap orphaned foreground bash trees; re-attach surviving detached jobs."""
        for row in await self._ledger.list_running_local_jobs():
            rec = _row_to_job(row)
            if rec.job_id in self._procs or rec.job_id in self._waiters:
                continue
            if rec.kind == "foreground":
                await self._reap_foreground(rec)
                continue
            alive = await asyncio.to_thread(
                _group_alive, rec.pgid, rec.started_token
            )
            if not alive:
                await self._ledger.finish_local_job(
                    rec.job_id,
                    status="lost",
                    exited_at=utc_now(),
                    exit_code=None,
                )
                continue
            waiter = asyncio.create_task(self._watch_adopted(rec))
            self._waiters[rec.job_id] = waiter
            waiter.add_done_callback(self._on_waiter_done(rec.job_id))

    async def _watch_adopted(
        self, rec: LocalJobRecord, *, leader_exit_code: int | None = None
    ) -> None:
        status, rss_mb = await self._supervise(rec)
        if status in ("timeout", "memory_exceeded"):
            await asyncio.to_thread(_kill_tree_and_group, rec.pgid)
        if status == "memory_exceeded":
            self._record_rss_kill(rec, rss_mb)
        trim_log(Path(rec.log_path))
        killed = rec.job_id in self._killed
        self._killed.discard(rec.job_id)
        if killed:
            status = "killed"
        await self._ledger.finish_local_job(
            rec.job_id,
            status=status,
            exited_at=utc_now(),
            exit_code=(-9 if status != "exited" else leader_exit_code),
        )

    async def close(self) -> None:
        """Cancel local waiter tasks without killing detached user jobs."""
        self._closed = True
        waiters = list(self._waiters.values())
        self._waiters.clear()
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
        self._procs.clear()
