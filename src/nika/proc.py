"""Bounded asynchronous subprocess execution with process-group cleanup."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import tempfile
import threading
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

_OUTPUT_READ_CHUNK_BYTES = 8192
_POST_KILL_WAIT_SECONDS = 2.0
_TREE_TRACK_WARMUP_SECONDS = (0.05, 0.15, 0.35, 0.75)
_TREE_TRACK_POLL_SECONDS = 2.0
_PS_ENV = {"LC_ALL": "C", "LANG": "C", "PATH": os.defpath}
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
    stdout_captured_bytes: int = 0
    stderr_captured_bytes: int = 0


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


def _decode_utf8_prefix(data: bytes) -> str:
    """Decode captured bytes without emitting U+FFFD for a split tail char."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.end >= len(data):
            return data[: exc.start].decode("utf-8", errors="replace")
        return data.decode("utf-8", errors="replace")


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


@dataclass(frozen=True)
class ProcessTreeSnapshot:
    """POSIX snapshot of a process group/session and all PPID descendants."""

    pids: tuple[int, ...] = ()
    pgid_tokens: Mapping[int, str] = field(default_factory=dict)
    rss_mb: float = 0.0


_EMPTY_TREE = ProcessTreeSnapshot()


def _run_ps(args: Sequence[str]) -> list[str]:
    if os.name == "nt":
        return []
    try:
        proc = subprocess.run(
            ["ps", *args],
            capture_output=True,
            text=True,
            env=_PS_ENV,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return proc.stdout.splitlines()


def _leader_lstart_tokens(pgid: int) -> set[str]:
    out: set[str] = set()
    for ln in _run_ps(["-o", "stat=,lstart=", "-p", str(pgid)]):
        stat, _, lstart = ln.strip().partition(" ")
        if lstart.strip() and not stat.startswith("Z"):
            out.add(lstart.strip())
    return out


def _table_lstart_tokens(pgid: int) -> set[str]:
    out: set[str] = set()
    for ln in _run_ps(["-axo", "pgid=,stat=,lstart="]):
        parts = ln.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        if int(parts[0]) == pgid and not parts[1].startswith("Z"):
            out.add(parts[2].strip())
    return out


def posix_group_start_tokens(pgid: int) -> set[str]:
    """Return LC_ALL=C lstart tokens for non-zombie processes in pgid."""
    if os.name == "nt" or pgid <= 1:
        return set()
    return _leader_lstart_tokens(pgid) or _table_lstart_tokens(pgid)


def _posix_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def posix_group_alive(pgid: int, started_token: str) -> bool:
    """True iff pgid exists and a non-empty started_token matches its lstart."""
    if os.name == "nt" or pgid <= 1 or not started_token:
        return False
    if not _posix_group_exists(pgid):
        return False
    return started_token in posix_group_start_tokens(pgid)


def _parse_ps_row(line: str) -> tuple[int, int, int, int, int, str] | None:
    parts = line.split(None, 5)
    if len(parts) < 5:
        return None
    try:
        pid, ppid, pgid, sess, rss_kib = (int(p) for p in parts[:5])
    except ValueError:
        return None
    lstart = parts[5].strip() if len(parts) > 5 else ""
    return pid, ppid, pgid, sess, rss_kib, lstart


_PsEntry = tuple[int, int, int, str]


def _seed_ps_tree(
    lines: Sequence[str], seeds: set[int]
) -> tuple[dict[int, list[_PsEntry]], list[_PsEntry]]:
    children: dict[int, list[_PsEntry]] = {}
    queue: list[_PsEntry] = []
    for line in lines:
        row = _parse_ps_row(line)
        if row is None:
            continue
        pid, ppid, pgid, sess, rss_kib, lstart = row
        entry = (pid, pgid, rss_kib, lstart)
        children.setdefault(ppid, []).append(entry)
        if pid in seeds or pgid in seeds or sess in seeds:
            queue.append(entry)
    return children, queue


def _collect_ps_tree(
    children: dict[int, list[_PsEntry]], queue: list[_PsEntry]
) -> ProcessTreeSnapshot:
    own_pgid = os.getpgrp()
    seen: set[int] = set()
    pids: list[int] = []
    pgid_tokens: dict[int, str] = {}
    total_rss_kib = 0
    while queue:
        pid, pgid, rss_kib, lstart = queue.pop()
        if pid <= 1 or pid in seen:
            continue
        seen.add(pid)
        pids.append(pid)
        total_rss_kib += rss_kib
        if pgid > 1 and pgid != own_pgid and lstart and pgid not in pgid_tokens:
            pgid_tokens[pgid] = lstart
        queue.extend(children.get(pid, ()))
    return ProcessTreeSnapshot(
        pids=tuple(pids),
        pgid_tokens=pgid_tokens,
        rss_mb=total_rss_kib / 1024.0,
    )


def _posix_tree(
    root_pid: int, extra_seeds: Iterable[int] = ()
) -> ProcessTreeSnapshot:
    """Snapshot root_pid's group, session, and all PPID descendant trees."""
    seeds = {s for s in (root_pid, *extra_seeds) if s > 1}
    if os.name == "nt" or not seeds:
        return _EMPTY_TREE
    lines = _run_ps(["-axo", "pid=,ppid=,pgid=,sess=,rss=,lstart="])
    children, queue = _seed_ps_tree(lines, seeds)
    return _collect_ps_tree(children, queue)


def process_tree_snapshot(
    root_pid: int, *, extra_seeds: Iterable[int] = ()
) -> ProcessTreeSnapshot:
    """Public read-only snapshot of root_pid's process tree and PGID tokens."""
    return _posix_tree(root_pid, extra_seeds)


def _sigkill_root(root_pid: int) -> None:
    if root_pid > 1 and root_pid not in (os.getpid(), os.getpgrp()):
        with suppress(OSError):
            os.killpg(root_pid, signal.SIGKILL)
        with suppress(OSError):
            os.kill(root_pid, signal.SIGKILL)


def _sigkill_descendants(snap: ProcessTreeSnapshot, root_pid: int) -> None:
    own_pid = os.getpid()
    for pgid in snap.pgid_tokens:
        if pgid != root_pid:
            with suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)
    for pid in reversed(snap.pids):
        if pid not in (root_pid, own_pid):
            with suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def _kill_tracked_pgids(
    tracked_pgids: Mapping[int, str],
    already_killed: Mapping[int, str],
    root_pid: int,
) -> None:
    own_pgid = os.getpgrp()
    for pgid, token in tracked_pgids.items():
        if pgid <= 1 or pgid in (root_pid, own_pgid) or pgid in already_killed:
            continue
        if posix_group_alive(pgid, token):
            sub = _posix_tree(pgid)
            _sigkill_root(pgid)
            _sigkill_descendants(sub, pgid)


def kill_process_tree(
    root_pid: int, *, tracked_pgids: Mapping[int, str] | None = None
) -> None:
    """Snapshot PPID links, SIGKILL root group first, then descendants/tracked."""
    if os.name == "nt":
        return
    killed: Mapping[int, str] = {}
    if root_pid > 1 and root_pid not in (os.getpid(), os.getpgrp()):
        snap = _posix_tree(root_pid)
        _sigkill_root(root_pid)
        _sigkill_descendants(snap, root_pid)
        killed = snap.pgid_tokens
    if tracked_pgids:
        _kill_tracked_pgids(tracked_pgids, killed, root_pid)


@asynccontextmanager
async def track_descendant_pgids(
    proc: asyncio.subprocess.Process,
    on_pgids: Callable[[Mapping[int, str]], Awaitable[None]] | None = None,
) -> AsyncIterator[dict[int, str]]:
    """Record descendant PGIDs (incl. setsid escapees) while proc runs >50ms."""
    tracked: dict[int, str] = {}
    if os.name == "nt":
        yield tracked
        return

    async def _scan() -> None:
        snap = await asyncio.to_thread(_posix_tree, proc.pid)
        new = {
            pgid: tok
            for pgid, tok in snap.pgid_tokens.items()
            if tok and pgid != proc.pid and pgid not in tracked
        }
        if new:
            tracked.update(new)
            if on_pgids is not None:
                await on_pgids(new)

    async def _poll() -> None:
        for delay in _TREE_TRACK_WARMUP_SECONDS:
            await asyncio.sleep(delay)
            if proc.returncode is not None:
                return
            await _scan()
        while proc.returncode is None:
            await asyncio.sleep(_TREE_TRACK_POLL_SECONDS)
            if proc.returncode is not None:
                return
            await _scan()

    task = asyncio.create_task(_poll())
    try:
        yield tracked
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def kill_and_reap_group(
    proc: asyncio.subprocess.Process,
    *,
    tracked_pgids: Mapping[int, str] | None = None,
) -> None:
    """SIGKILL the child process tree (or taskkill tree) and reap the child."""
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
        await asyncio.to_thread(
            kill_process_tree, proc.pid, tracked_pgids=tracked_pgids
        )
    with suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=_POST_KILL_WAIT_SECONDS)


async def _kill_and_reap(
    proc: asyncio.subprocess.Process,
    comm: asyncio.Task[tuple[_CapturedPipe, _CapturedPipe, int]],
    tracked_pgids: Mapping[int, str] | None = None,
) -> None:
    await kill_and_reap_group(proc, tracked_pgids=tracked_pgids)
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


async def _drive_process(
    proc: asyncio.subprocess.Process,
    comm: asyncio.Task[tuple[_CapturedPipe, _CapturedPipe, int]],
    *,
    max_seconds: float,
    cancel: asyncio.Event | None,
    on_start: Callable[[asyncio.subprocess.Process], Awaitable[None]] | None,
    tracked_pgids: dict[int, str],
) -> BoundedProcessResult:
    cancel_task = (
        asyncio.create_task(cancel.wait()) if cancel is not None else None
    )
    try:
        if on_start is not None:
            await on_start(proc)
        status = await _wait_for_completion(
            comm, cancel, cancel_task, max_seconds
        )
        if status != "done":
            await _kill_and_reap(proc, comm, tracked_pgids)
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
            stdout=_decode_utf8_prefix(out_cap.data),
            stderr=_decode_utf8_prefix(err_cap.data),
            stdout_truncated_bytes=max(
                0, out_cap.total_bytes - len(out_cap.data)
            ),
            stderr_truncated_bytes=max(
                0, err_cap.total_bytes - len(err_cap.data)
            ),
            stdout_spill_path=out_cap.spill_path,
            stderr_spill_path=err_cap.spill_path,
            stdout_captured_bytes=len(out_cap.data),
            stderr_captured_bytes=len(err_cap.data),
        )
    except BaseException:
        await _kill_and_reap(proc, comm, tracked_pgids)
        raise
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
            with suppress(asyncio.CancelledError):
                await cancel_task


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
    on_start: Callable[[asyncio.subprocess.Process], Awaitable[None]]
    | None = None,
    on_finish: Callable[[BoundedProcessResult | None], Awaitable[None]]
    | None = None,
    on_pgids: Callable[[Mapping[int, str]], Awaitable[None]] | None = None,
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
    result: BoundedProcessResult | None = None
    try:
        async with track_descendant_pgids(proc, on_pgids) as tracked:
            result = await _drive_process(
                proc,
                comm,
                max_seconds=max_seconds,
                cancel=cancel,
                on_start=on_start,
                tracked_pgids=tracked,
            )
        return result
    finally:
        if on_finish is not None:
            await on_finish(result)
