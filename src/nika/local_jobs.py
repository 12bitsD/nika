"""Local detached bash jobs: process-group supervision, log tailing, job_ctl."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import uuid
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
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
        )
        await self._ledger.insert_local_job(record.to_dict())
        self._procs[job_id] = proc
        waiter = asyncio.create_task(
            self._watch(job_id, proc, _clamp_timeout(timeout_seconds))
        )
        self._waiters[job_id] = waiter
        waiter.add_done_callback(lambda _: self._waiters.pop(job_id, None))
        return record

    async def _watch(
        self,
        job_id: str,
        proc: asyncio.subprocess.Process,
        max_seconds: float | None,
    ) -> None:
        status = "exited"
        try:
            if max_seconds is None:
                await proc.wait()
            else:
                await asyncio.wait_for(proc.wait(), timeout=max_seconds)
        except TimeoutError:
            status = "timeout"
            await kill_and_reap_group(proc)
        finally:
            self._procs.pop(job_id, None)
        if job_id in self._killed:
            self._killed.discard(job_id)
            status = "killed"
        rec = await self.get(job_id)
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
        return _read_log_tail(Path(rec.log_path), tail_lines)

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
            with suppress(OSError):
                os.killpg(rec.pgid, signal.SIGKILL)
            _trim_log(Path(rec.log_path))
            await self._ledger.finish_local_job(
                job_id, status="killed", exited_at=utc_now(), exit_code=-9
            )
        return await self.get(job_id)

    async def reconcile(self) -> None:
        """Mark stale running rows whose process group no longer exists."""
        for row in await self._ledger.list_running_local_jobs():
            rec = _row_to_job(row)
            if rec.job_id in self._procs:
                continue
            try:
                os.kill(rec.pgid, 0)
            except ProcessLookupError:
                await self._ledger.finish_local_job(
                    rec.job_id,
                    status="lost",
                    exited_at=utc_now(),
                    exit_code=None,
                )
            except PermissionError:
                continue

    async def close(self) -> None:
        """Kill and reap every job still supervised by this manager."""
        for job_id in list(self._procs):
            self._killed.add(job_id)
        await asyncio.gather(
            *(kill_and_reap_group(proc) for proc in list(self._procs.values())),
            return_exceptions=True,
        )
        await asyncio.gather(
            *list(self._waiters.values()), return_exceptions=True
        )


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
