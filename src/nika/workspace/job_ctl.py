"""job_ctl tool schema/registration and bounded log-tail helpers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
)

from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime, read_only_refiner

if TYPE_CHECKING:
    from .local_jobs import LocalJobManager

MAX_LOCAL_JOB_LOG_BYTES = 1_048_576
_TAIL_READ_BYTES = 262_144
_RUNNING_LOG_HIGH_WATER = 2 * MAX_LOCAL_JOB_LOG_BYTES
_JOB_ROLES = ["main", "coder", "doc_research", "eval", "top_talent"]
_JOB_CTL_READ_ACTIONS = frozenset({"status", "logs"})


def trim_log(path: Path) -> None:
    """Keep only the last MAX_LOCAL_JOB_LOG_BYTES of a finished job log."""
    with suppress(OSError):
        if path.stat().st_size > MAX_LOCAL_JOB_LOG_BYTES:
            with path.open("rb") as fp:
                fp.seek(-MAX_LOCAL_JOB_LOG_BYTES, os.SEEK_END)
                tail = fp.read(MAX_LOCAL_JOB_LOG_BYTES)
            path.write_bytes(tail)


def cap_running_log(path: Path) -> None:
    with suppress(OSError):
        if path.stat().st_size > _RUNNING_LOG_HIGH_WATER:
            trim_log(path)


def read_log_tail(path: Path, tail_lines: int) -> str:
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
