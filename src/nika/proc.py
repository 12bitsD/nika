"""Bounded asynchronous subprocess execution with process-group cleanup."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import tempfile
import threading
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
    stdout_truncated_bytes: int = 0
    stderr_truncated_bytes: int = 0
    stdout_spill_path: str | None = None
    stderr_spill_path: str | None = None


_SPILL_LOCK = threading.Lock()
_REGISTERED_SPILL_FILES: set[Path] = set()


def _register_spill_file(path_str: str) -> None:
    with _SPILL_LOCK:
        _REGISTERED_SPILL_FILES.add(Path(path_str).resolve())


def is_registered_spill_file(path: Path) -> bool:
    """Return True only for spill files created by this process and not yet cleaned."""
    with _SPILL_LOCK:
        return path in _REGISTERED_SPILL_FILES


def _unlink_quiet(path_str: str) -> None:
    with _SPILL_LOCK:
        _REGISTERED_SPILL_FILES.discard(Path(path_str).resolve())
    with suppress(OSError):
        os.unlink(path_str)


@dataclass(frozen=True)
class _CapturedPipe:
    data: bytes
    total_bytes: int
    spill_path: str | None = None

    def cleanup_spill(self) -> None:
        if self.spill_path:
            _unlink_quiet(self.spill_path)


def bash_spill_dir_path() -> Path:
    return (
        Path(tempfile.gettempdir()).resolve()
        / f"nika-bash-spill-{os.getuid()}"
    )


def bash_spill_dir() -> Path:
    """User-private directory holding overflow logs from the bash tool."""
    path = bash_spill_dir_path()
    path.mkdir(mode=0o700, exist_ok=True)
    with suppress(OSError):
        path.chmod(0o700)
    return path


async def _read_capped(
    stream: asyncio.StreamReader,
    max_output_bytes: int,
    *,
    label: str = "stdout",
    spill_output: bool = False,
) -> _CapturedPipe:
    """Drain the pipe fully; optionally spill overflow to ``bash_spill_dir``."""
    data = bytearray()
    total = 0
    spill_path: str | None = None
    spill_fh = None
    try:
        while True:
            chunk = await stream.read(_OUTPUT_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if spill_fh is not None:
                spill_fh.write(chunk)
                continue
            remaining = max_output_bytes - len(data)
            if len(chunk) <= remaining:
                data.extend(chunk)
                continue
            if remaining > 0:
                data.extend(chunk[:remaining])
            if not spill_output:
                continue
            fd, spill_path = tempfile.mkstemp(
                prefix=f"nika-bash-{label}-",
                suffix=".log",
                dir=bash_spill_dir(),
            )
            _register_spill_file(spill_path)
            spill_fh = os.fdopen(fd, "wb")
            spill_fh.write(data)
            spill_fh.write(chunk[remaining:])
    except BaseException:
        if spill_path:
            _unlink_quiet(spill_path)
        raise
    finally:
        if spill_fh is not None:
            with suppress(OSError):
                spill_fh.close()
    return _CapturedPipe(bytes(data), total, spill_path)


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
    *,
    spill_output: bool = False,
) -> tuple[_CapturedPipe, _CapturedPipe, int]:
    if proc.stdout is None or proc.stderr is None:
        raise RuntimeError("Subprocess output pipes were not created")
    async with asyncio.TaskGroup() as tasks:
        stdout_task = tasks.create_task(
            _read_capped(
                proc.stdout,
                max_output_bytes,
                label="stdout",
                spill_output=spill_output,
            )
        )
        stderr_task = tasks.create_task(
            _read_capped(
                proc.stderr,
                max_output_bytes,
                label="stderr",
                spill_output=spill_output,
            )
        )
        if stdin_bytes is not None:
            tasks.create_task(_feed_stdin(proc, stdin_bytes))
    out_cap = stdout_task.result()
    err_cap = stderr_task.result()
    return out_cap, err_cap, await proc.wait()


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
    comm: asyncio.Task[tuple[_CapturedPipe, _CapturedPipe, int]],
) -> None:
    await kill_and_reap_group(proc)
    with suppress(TimeoutError):
        await asyncio.wait_for(
            asyncio.shield(comm), timeout=_POST_KILL_WAIT_SECONDS
        )
    if comm.done() and not comm.cancelled() and comm.exception() is None:
        out_cap, err_cap, _ = comm.result()
        out_cap.cleanup_spill()
        err_cap.cleanup_spill()
    elif not comm.done():
        comm.cancel()
        with suppress(asyncio.CancelledError):
            await comm


async def _wait_for_completion(
    comm: asyncio.Task[tuple[_CapturedPipe, _CapturedPipe, int]],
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
    spill_output: bool = False,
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
        _collect_process_output(
            proc, stdin_bytes, max_output_bytes, spill_output=spill_output
        )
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
        out_cap, err_cap, returncode = await comm
        return BoundedProcessResult(
            returncode=returncode,
            stdout=out_cap.data.decode("utf-8", errors="replace"),
            stderr=err_cap.data.decode("utf-8", errors="replace"),
            stdout_truncated_bytes=max(
                0, out_cap.total_bytes - len(out_cap.data)
            ),
            stderr_truncated_bytes=max(
                0, err_cap.total_bytes - len(err_cap.data)
            ),
            stdout_spill_path=out_cap.spill_path,
            stderr_spill_path=err_cap.spill_path,
        )
    except asyncio.CancelledError:
        await _kill_and_reap(proc, comm)
        raise
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
            with suppress(asyncio.CancelledError):
                await cancel_task
