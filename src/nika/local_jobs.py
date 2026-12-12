"""Local detached bash jobs: process-group supervision, log tailing, job_ctl."""

from __future__ import annotations

import asyncio
import json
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

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
    utc_now,
)

from .db import NikaLedger
from .proc import kill_and_reap_group
from .tool_actions import ActionSchema, ActionSpec
from .tools import NikaToolRuntime, read_only_refiner
from .workspace import _sanitize_env

DEFAULT_LOCAL_JOB_TIMEOUT = 3600
MAX_LOCAL_JOB_TIMEOUT = 86400
MAX_LOCAL_JOB_LOG_BYTES = 1_048_576
_TAIL_READ_BYTES = 262_144
_RUNNING_LOG_HIGH_WATER = 2 * MAX_LOCAL_JOB_LOG_BYTES
_ADOPTED_POLL_SECONDS = 2.0
_ADOPTED_END_STATUS = {
    (True, True): "timeout",
    (True, False): "timeout",
    (False, True): "killed",
    (False, False): "exited",
}
_POST_KILL_WAIT_SECONDS = 3.0
_JOB_ROLES = ["main", "coder", "doc_research", "eval", "top_talent"]


@dataclass(frozen=True)
class LocalJobRecord:
    """Persisted state of one detached local background job."""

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
    )


def _clamp_timeout(value: float | None) -> float | None:
    if value is None:
        return float(DEFAULT_LOCAL_JOB_TIMEOUT)
    if value == 0:
        return None
    return max(0.1, min(float(value), float(MAX_LOCAL_JOB_TIMEOUT)))


def _trim_log(path: Path) -> None:
    with suppress(OSError):
        if path.stat().st_size > MAX_LOCAL_JOB_LOG_BYTES:
            with path.open("rb") as fp:
                fp.seek(-MAX_LOCAL_JOB_LOG_BYTES, os.SEEK_END)
                tail = fp.read(MAX_LOCAL_JOB_LOG_BYTES)
            path.write_bytes(tail)


def _cap_running_log(path: Path) -> None:
    with suppress(OSError):
        if path.stat().st_size > _RUNNING_LOG_HIGH_WATER:
            _trim_log(path)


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


def _read_log_tail(path: Path, tail_lines: int) -> str:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return ""
    with path.open("rb") as fp:
        fp.seek(max(0, size - _TAIL_READ_BYTES))
        raw = fp.read(_TAIL_READ_BYTES)
    if size > _TAIL_READ_BYTES:
        _, _, raw = raw.partition(b"\n")
    lines = raw.decode("utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max(1, tail_lines) :])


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
        )
        await self._ledger.insert_local_job(record.to_dict())
        self._procs[job_id] = proc
        waiter = asyncio.create_task(
            self._watch(job_id, proc, max_seconds)
        )
        self._waiters[job_id] = waiter
        waiter.add_done_callback(self._on_waiter_done(job_id))
        return record

    async def _watch(
        self,
        job_id: str,
        proc: asyncio.subprocess.Process,
        max_seconds: float | None,
    ) -> None:
        status = "exited"
        try:
            async with asyncio.timeout(max_seconds):
                await proc.wait()
        except TimeoutError:
            status = "timeout"
            await kill_and_reap_group(proc)
        finally:
            self._procs.pop(job_id, None)
        if job_id in self._killed:
            self._killed.discard(job_id)
            status = "killed"
        rec = await self.get(job_id)
        if self._closed:
            return
        if status == "exited" and rec is not None:
            alive = await asyncio.to_thread(
                _group_alive, proc.pid, rec.started_token
            )
            if alive:
                await self._watch_adopted(rec, leader_exit_code=proc.returncode)
                return
        if rec is not None:
            _trim_log(Path(rec.log_path))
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
        await asyncio.to_thread(_cap_running_log, path)
        return await asyncio.to_thread(_read_log_tail, path, tail_lines)

    async def kill(self, job_id: str) -> LocalJobRecord | None:
        rec = await self.get(job_id)
        if rec is None or rec.status != "running":
            return rec
        proc = self._procs.get(job_id)
        if proc is not None:
            self._killed.add(job_id)
            await kill_and_reap_group(proc)
            waiter = self._waiters.get(job_id)
            if waiter is not None:
                await asyncio.shield(waiter)
        else:
            alive = await asyncio.to_thread(
                _group_alive, rec.pgid, rec.started_token
            )
            if alive:
                with suppress(OSError):
                    os.killpg(rec.pgid, signal.SIGKILL)
            _trim_log(Path(rec.log_path))
            await self._ledger.finish_local_job(
                job_id, status="killed", exited_at=utc_now(), exit_code=-9
            )
            adopted = self._waiters.pop(job_id, None)
            if adopted is not None:
                adopted.cancel()
                await asyncio.gather(adopted, return_exceptions=True)
        return await self.get(job_id)

    async def reconcile(self) -> None:
        """Re-attach poll waiters to surviving groups; mark dead groups lost."""
        for row in await self._ledger.list_running_local_jobs():
            rec = _row_to_job(row)
            if rec.job_id in self._procs or rec.job_id in self._waiters:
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
        deadline = _job_deadline(rec)
        while True:
            alive = await asyncio.to_thread(
                _group_alive, rec.pgid, rec.started_token
            )
            timed_out = deadline is not None and time.time() >= deadline
            if timed_out and alive:
                with suppress(OSError):
                    os.killpg(rec.pgid, signal.SIGKILL)
            if timed_out or not alive:
                _trim_log(Path(rec.log_path))
                killed = rec.job_id in self._killed
                self._killed.discard(rec.job_id)
                status = _ADOPTED_END_STATUS[(timed_out, killed)]
                await self._ledger.finish_local_job(
                    rec.job_id,
                    status=status,
                    exited_at=utc_now(),
                    exit_code=(
                        -9 if status != "exited" else leader_exit_code
                    ),
                )
                return
            _cap_running_log(Path(rec.log_path))
            await asyncio.sleep(_ADOPTED_POLL_SECONDS)

    async def close(self) -> None:
        """Cancel local waiter tasks without killing detached user jobs."""
        self._closed = True
        waiters = list(self._waiters.values())
        self._waiters.clear()
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
        self._procs.clear()


JOB_CTL_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "status": ActionSpec(
            required=("job_id",),
            properties={"job_id": {"type": "string", "description": "任务 ID"}},
        ),
        "logs": ActionSpec(
            required=("job_id",),
            properties={
                "job_id": {"type": "string", "description": "任务 ID"},
                "tail_lines": {
                    "type": "integer",
                    "description": "日志尾部行数，默认 100",
                },
            },
        ),
        "kill": ActionSpec(
            required=("job_id",),
            properties={
                "job_id": {
                    "type": "string",
                    "description": "要终止的本机任务 ID",
                }
            },
        ),
    },
)

JOB_CTL_SPEC = ToolSpec(
    name="job_ctl",
    description="查看、读取日志或终止本机 bash(detach=true) 后台任务",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["status", "logs", "kill"],
                "description": "status 查状态，logs 读日志尾部，kill 终止进程组",
            },
            "job_id": {"type": "string"},
            "tail_lines": {"type": "integer", "minimum": 1, "maximum": 5000},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)
_JOB_CTL_READ_ACTIONS = frozenset({"status", "logs"})


def register_local_job_tools(
    runtime: NikaToolRuntime, manager: LocalJobManager
) -> None:
    """Register job_ctl for inspecting and stopping local detached jobs."""

    async def _handle(args: Mapping[str, Any], ctx: ToolContext) -> ToolOutcome:
        del ctx
        action = str(args["action"])
        job_id = str(args["job_id"]).strip()
        if not job_id:
            return Completed("job_id is required", is_error=True)
        if action == "logs":
            text = await manager.tail_log(
                job_id, int(args.get("tail_lines", 100))
            )
            if text is None:
                return Completed(
                    f"Local job not found: {job_id}", is_error=True
                )
            return Completed(text or "(log is empty)")
        rec = await (
            manager.kill(job_id) if action == "kill" else manager.get(job_id)
        )
        if rec is None:
            return Completed(f"Local job not found: {job_id}", is_error=True)
        return Completed(
            json.dumps(rec.to_dict(), ensure_ascii=False),
            structured=rec.to_dict(),
        )

    runtime.register(
        JOB_CTL_SPEC,
        _handle,
        roles=_JOB_ROLES,
        refiner=read_only_refiner(_JOB_CTL_READ_ACTIONS),
        actions=JOB_CTL_ACTION_SCHEMA,
    )
