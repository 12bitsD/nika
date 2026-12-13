"""Bounded asynchronous subprocess execution with process-group cleanup."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_OUTPUT_READ_CHUNK_BYTES = 8192
_POST_KILL_WAIT_SECONDS = 2.0
_WaitStatus = Literal["done", "timeout", "cancelled"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BoundedProcessResult:
    """Captured process output and the reason execution stopped."""

    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False


async def _read_capped(
    stream: asyncio.StreamReader, max_output_bytes: int
) -> bytes:
    data = bytearray()
    while True:
        chunk = await stream.read(_OUTPUT_READ_CHUNK_BYTES)
        if not chunk:
            break
        remaining = max_output_bytes - len(data)
        if remaining > 0:
            data.extend(chunk[:remaining])
    return bytes(data)


async def _feed_stdin(
    proc: asyncio.subprocess.Process, stdin_bytes: bytes
) -> None:
    if proc.stdin is None:
        raise RuntimeError("Subprocess stdin pipe was not created")
    try:
        with suppress(BrokenPipeError, ConnectionResetError):
            proc.stdin.write(stdin_bytes)
            await proc.stdin.drain()
    finally:
        proc.stdin.close()


async def _collect_process_output(
    proc: asyncio.subprocess.Process,
    stdin_bytes: bytes | None,
    max_output_bytes: int,
) -> tuple[bytes, bytes, int]:
    if proc.stdout is None or proc.stderr is None:
        raise RuntimeError("Subprocess output pipes were not created")
    async with asyncio.TaskGroup() as tasks:
        stdout_task = tasks.create_task(
            _read_capped(proc.stdout, max_output_bytes)
        )
        stderr_task = tasks.create_task(
            _read_capped(proc.stderr, max_output_bytes)
        )
        if stdin_bytes is not None:
            tasks.create_task(_feed_stdin(proc, stdin_bytes))
    out_b = stdout_task.result()
    err_b = stderr_task.result()
    return out_b, err_b, await proc.wait()


async def kill_and_reap_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the child process group (or taskkill tree) and reap the child."""
    if os.name == "nt":
        completed: subprocess.CompletedProcess[bytes] | None = None
        with suppress(OSError):
            try:
                completed = await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                )
            except subprocess.TimeoutExpired:
                completed = None
        if completed is None or completed.returncode != 0:
            logger.warning(
                "taskkill failed for pid %s; falling back to proc.kill()",
                proc.pid,
            )
            with suppress(OSError):
                proc.kill()
    else:
        with suppress(OSError):
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", None)
            if killpg is not None and sigkill is not None:
                killpg(proc.pid, sigkill)
    with suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=_POST_KILL_WAIT_SECONDS)


async def _kill_and_reap(
    proc: asyncio.subprocess.Process,
    comm: asyncio.Task[tuple[bytes, bytes, int]],
) -> None:
    await kill_and_reap_group(proc)
    with suppress(TimeoutError):
        await asyncio.wait_for(
            asyncio.shield(comm), timeout=_POST_KILL_WAIT_SECONDS
        )
    if not comm.done():
        comm.cancel()
        with suppress(asyncio.CancelledError):
            await comm


async def _wait_for_completion(
    comm: asyncio.Task[tuple[bytes, bytes, int]],
    cancel: asyncio.Event | None,
    cancel_task: asyncio.Task[bool] | None,
    max_seconds: float,
) -> _WaitStatus:
    if cancel_task is None:
        try:
            await asyncio.wait_for(asyncio.shield(comm), timeout=max_seconds)
        except TimeoutError:
            return "timeout"
        return "done"
    done, _ = await asyncio.wait(
        {comm, cancel_task},
        timeout=max_seconds,
        return_when=asyncio.FIRST_COMPLETED,
    )
    if cancel_task in done or (cancel is not None and cancel.is_set()):
        return "cancelled"
    return "done" if comm in done else "timeout"


async def run_bounded_process(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    stdin_bytes: bytes | None = None,
    max_seconds: float = 30.0,
    cancel: asyncio.Event | None = None,
    max_output_bytes: int = 65_536,
) -> BoundedProcessResult:
    """Run a process with capped pipes and kill its process tree on early exit."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    comm = asyncio.create_task(
        _collect_process_output(proc, stdin_bytes, max_output_bytes)
    )
    cancel_task = (
        asyncio.create_task(cancel.wait()) if cancel is not None else None
    )
    try:
        status = await _wait_for_completion(
            comm, cancel, cancel_task, max_seconds
        )
        if status != "done":
            await _kill_and_reap(proc, comm)
            return BoundedProcessResult(
                returncode=None,
                stdout="",
                stderr="",
                timed_out=status == "timeout",
                cancelled=status == "cancelled",
            )
        out_b, err_b, returncode = await comm
        return BoundedProcessResult(
            returncode=returncode,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
        )
    except asyncio.CancelledError:
        await _kill_and_reap(proc, comm)
        raise
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
            with suppress(asyncio.CancelledError):
                await cancel_task
