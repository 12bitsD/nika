"""Bounded asynchronous subprocess execution with process-group cleanup."""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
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
from types import MappingProxyType
from typing import Any, Literal, Protocol

_OUTPUT_READ_CHUNK_BYTES = 8192
_POST_KILL_WAIT_SECONDS = 2.0
_TREE_TRACK_POLL_SECONDS = 2.0
_RSS_WATCH_POLL_SECONDS = 1.0
_DEFAULT_SNAPSHOT_INTERVAL_S = 1.0
_SNAPSHOT_BURST_INTERVAL_S = 0.05
_SNAPSHOT_BURST_WINDOW_S = 1.0
_TRACK_READ_BURST_S = 0.03
_TABLE_WAIT_TIMEOUT_S = 3.0
_PS_TABLE_ARGS = (
    "-axo",
    "pid=,ppid=,pgid=,sess=,rss=,stat=,lstart=",
)
_PS_ENV = {"LC_ALL": "C", "LANG": "C", "PATH": os.defpath}
_VM_STAT_PAGE = re.compile(r"page size of (\d+) bytes")
_VM_STAT_LINE = re.compile(r"^(Pages [a-z ]+?):\s+(\d+)\.")
_WaitStatus = Literal["done", "timeout", "cancelled", "memory"]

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
    memory_exceeded: bool = False
    observed_rss_mb: float = 0.0
    memory_kill_reason: str = ""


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


@dataclass(frozen=True)
class ProcessEntry:
    """One row of the sampled process table."""

    pid: int
    ppid: int
    pgid: int
    sess: int
    rss_kib: int
    stat: str
    lstart: str

    @property
    def zombie(self) -> bool:
        return self.stat.startswith("Z")


@dataclass(frozen=True)
class ProcessTable:
    """Immutable process table with pid/ppid/pgid indexes.

    Every reader (descendant tracking, RSS fuses, liveness probes, kill
    paths) derives its view from one shared snapshot so N concurrent tasks
    cost one ``ps`` scan per tick instead of N.
    """

    taken_at: float
    entries: tuple[ProcessEntry, ...]
    by_pid: Mapping[int, ProcessEntry]
    children: Mapping[int, tuple[int, ...]]
    by_pgid: Mapping[int, tuple[int, ...]]

    def pgid_lstart_tokens(self, pgid: int) -> set[str]:
        out: set[str] = set()
        for pid in self.by_pgid.get(pgid, ()):
            entry = self.by_pid[pid]
            if entry.lstart and not entry.zombie:
                out.add(entry.lstart)
        return out

    def tree(
        self, root_pid: int, extra_seeds: Iterable[int] = ()
    ) -> ProcessTreeSnapshot:
        seeds = {s for s in (root_pid, *extra_seeds) if s > 1}
        if not seeds:
            return _EMPTY_TREE
        own_pgid = os.getpgrp()
        queue = [
            entry
            for entry in self.entries
            if entry.pid in seeds
            or entry.pgid in seeds
            or entry.sess in seeds
        ]
        seen: set[int] = set()
        pids: list[int] = []
        pgid_tokens: dict[int, str] = {}
        total_rss_kib = 0
        while queue:
            entry = queue.pop()
            if entry.pid <= 1 or entry.pid in seen:
                continue
            seen.add(entry.pid)
            pids.append(entry.pid)
            total_rss_kib += entry.rss_kib
            if (
                entry.pgid > 1
                and entry.pgid != own_pgid
                and entry.lstart
                and not entry.zombie
                and entry.pgid not in pgid_tokens
            ):
                pgid_tokens[entry.pgid] = entry.lstart
            queue.extend(
                self.by_pid[child_pid]
                for child_pid in self.children.get(entry.pid, ())
                if child_pid not in seen
            )
        return ProcessTreeSnapshot(
            pids=tuple(pids),
            pgid_tokens=pgid_tokens,
            rss_mb=total_rss_kib / 1024.0,
        )


_EMPTY_TREE = ProcessTreeSnapshot()
_EMPTY_TABLE = ProcessTable(
    taken_at=0.0,
    entries=(),
    by_pid=MappingProxyType({}),
    children=MappingProxyType({}),
    by_pgid=MappingProxyType({}),
)


@dataclass(frozen=True)
class SystemMemorySnapshot:
    """Point-in-time host memory usage in MiB."""

    total_mb: float
    available_mb: float
    taken_at: float

    @property
    def free_pct(self) -> float:
        if self.total_mb <= 0:
            return 100.0
        return self.available_mb / self.total_mb * 100.0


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


def _parse_process_entry(line: str) -> ProcessEntry | None:
    parts = line.split(None, 6)
    if len(parts) < 6:
        return None
    try:
        pid, ppid, pgid, sess, rss_kib = (int(p) for p in parts[:5])
    except ValueError:
        return None
    lstart = parts[6].strip() if len(parts) > 6 else ""
    return ProcessEntry(pid, ppid, pgid, sess, rss_kib, parts[5], lstart)


def _build_process_table(
    lines: Sequence[str], taken_at: float
) -> ProcessTable:
    entries: list[ProcessEntry] = []
    children: dict[int, list[int]] = {}
    by_pgid: dict[int, list[int]] = {}
    by_pid: dict[int, ProcessEntry] = {}
    for line in lines:
        entry = _parse_process_entry(line)
        if entry is None:
            continue
        entries.append(entry)
        by_pid[entry.pid] = entry
        children.setdefault(entry.ppid, []).append(entry.pid)
        by_pgid.setdefault(entry.pgid, []).append(entry.pid)
    return ProcessTable(
        taken_at=taken_at,
        entries=tuple(entries),
        by_pid=MappingProxyType(by_pid),
        children=MappingProxyType(
            {ppid: tuple(pids) for ppid, pids in children.items()}
        ),
        by_pgid=MappingProxyType(
            {pgid: tuple(pids) for pgid, pids in by_pgid.items()}
        ),
    )


def _scan_process_table(taken_at: float | None = None) -> ProcessTable:
    stamp = time.monotonic() if taken_at is None else taken_at
    if os.name == "nt":
        return ProcessTable(
            taken_at=stamp,
            entries=(),
            by_pid=MappingProxyType({}),
            children=MappingProxyType({}),
            by_pgid=MappingProxyType({}),
        )
    return _build_process_table(_run_ps(_PS_TABLE_ARGS), stamp)


def _read_linux_memory(taken_at: float) -> SystemMemorySnapshot | None:
    try:
        raw = Path("/proc/meminfo").read_text(
            encoding="ascii", errors="replace"
        )
    except OSError:
        return None
    fields: dict[str, int] = {}
    for line in raw.splitlines():
        key, _, rest = line.partition(":")
        if key in ("MemTotal", "MemAvailable"):
            parts = rest.split()
            if parts and parts[0].isdigit():
                fields[key] = int(parts[0])
    total_kib = fields.get("MemTotal")
    available_kib = fields.get("MemAvailable")
    if not total_kib or available_kib is None:
        return None
    return SystemMemorySnapshot(
        total_mb=total_kib / 1024.0,
        available_mb=available_kib / 1024.0,
        taken_at=taken_at,
    )


def _read_darwin_memory(taken_at: float) -> SystemMemorySnapshot | None:
    proc = subprocess.run(
        ["vm_stat"],
        capture_output=True,
        text=True,
        env=_PS_ENV,
        timeout=2,
        check=False,
    )
    if proc.returncode != 0:
        return None
    page_match = _VM_STAT_PAGE.search(proc.stdout)
    page_size = int(page_match.group(1)) if page_match else 4096
    pages: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        match = _VM_STAT_LINE.match(line.strip())
        if match is not None:
            pages[match.group(1)] = int(match.group(2))
    available_pages = sum(
        pages.get(key, 0)
        for key in (
            "Pages free",
            "Pages inactive",
            "Pages speculative",
            "Pages purgeable",
        )
    )
    total_pages = int(os.sysconf("SC_PHYS_PAGES"))
    if total_pages <= 0:
        return None
    scale = page_size / (1024.0 * 1024.0)
    return SystemMemorySnapshot(
        total_mb=total_pages * scale,
        available_mb=available_pages * scale,
        taken_at=taken_at,
    )


def _read_system_memory() -> SystemMemorySnapshot | None:
    if os.name == "nt":
        return None
    taken_at = time.monotonic()
    try:
        if sys.platform == "darwin":
            return _read_darwin_memory(taken_at)
        return _read_linux_memory(taken_at)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _snapshot_interval_s() -> float:
    raw = os.environ.get("NIKA_PROC_SNAPSHOT_INTERVAL_S", "").strip()
    if not raw:
        return _DEFAULT_SNAPSHOT_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_SNAPSHOT_INTERVAL_S
    return value if value > 0 else _DEFAULT_SNAPSHOT_INTERVAL_S


@dataclass(eq=False)
class _AsyncScanWaiter:
    request_time: float
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[ProcessTable]


def _set_future_result(
    future: asyncio.Future[ProcessTable], table: ProcessTable
) -> None:
    if not future.done():
        future.set_result(table)


class ProcessTableSampler:
    """Single daemon thread sampling the process table and host memory.

    Scans run at ``interval_s`` while idle and at ``burst_interval_s`` for
    ``burst_window_s`` after a tracked process starts, so short-lived
    ``setsid`` escapees are observed while their PPID link still exists.
    Bursts are coalesced globally: N concurrent tasks share one scan.
    """

    def __init__(
        self,
        *,
        interval_s: float | None = None,
        burst_interval_s: float = _SNAPSHOT_BURST_INTERVAL_S,
        burst_window_s: float = _SNAPSHOT_BURST_WINDOW_S,
    ) -> None:
        resolved = _snapshot_interval_s() if interval_s is None else interval_s
        self.interval_s = max(0.01, resolved)
        self.burst_interval_s = max(0.01, burst_interval_s)
        self.burst_window_s = max(0.0, burst_window_s)
        self._cond = threading.Condition()
        self._table: ProcessTable | None = None
        self._memory: SystemMemorySnapshot | None = None
        self._memory_failed = False
        self._scan_started_at = 0.0
        self._pending_request_at: float | None = None
        self._burst_until = 0.0
        self._stop = False
        self._thread: threading.Thread | None = None
        self._async_waiters: list[_AsyncScanWaiter] = []
        self._last_demand_at = 0.0

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
            thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def latest(self) -> ProcessTable | None:
        with self._cond:
            return self._table

    def memory(self) -> SystemMemorySnapshot | None:
        with self._cond:
            cached = self._memory
            if cached is None:
                self._ensure_thread_locked()
        if cached is not None:
            return cached
        snapshot = _read_system_memory()
        with self._cond:
            if self._memory is None:
                self._memory = snapshot
            return self._memory

    def request_burst(self) -> None:
        with self._cond:
            self._last_demand_at = time.monotonic()
            self._ensure_thread_locked()
            self._burst_until = max(
                self._burst_until,
                time.monotonic() + self.burst_window_s,
            )
            self._cond.notify_all()

    def cached_memory(self) -> SystemMemorySnapshot | None:
        """Last published host memory sample without blocking on a scan."""
        with self._cond:
            return self._memory

    def memory_probe_state(self) -> Literal["pending", "ok", "failed"]:
        """Whether the last completed scan produced a host memory sample."""
        with self._cond:
            if self._memory is not None:
                return "ok"
            if self._memory_failed:
                return "failed"
            return "pending"

    def warm(self) -> None:
        """Start the sampler thread without waiting for its first scan."""
        with self._cond:
            self._last_demand_at = time.monotonic()
            self._ensure_thread_locked()

    def table_sync(self, *, fresh: bool = False) -> ProcessTable:
        with self._cond:
            self._ensure_thread_locked()
            if not fresh and self._table is not None:
                age = time.monotonic() - self._scan_started_at
                if age <= self.interval_s * 1.5:
                    return self._table
            self._last_demand_at = time.monotonic()
            request_time = time.monotonic()
            self._request_scan_locked(request_time)
            deadline = request_time + _TABLE_WAIT_TIMEOUT_S
            while self._scan_started_at < request_time:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            if (
                self._table is not None
                and self._scan_started_at >= request_time
            ):
                return self._table
        return _scan_process_table()

    async def table(self, *, fresh: bool = False) -> ProcessTable:
        with self._cond:
            self._ensure_thread_locked()
            if not fresh and self._table is not None:
                age = time.monotonic() - self._scan_started_at
                if age <= self.interval_s * 1.5:
                    return self._table
            self._last_demand_at = time.monotonic()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ProcessTable] = loop.create_future()
        with self._cond:
            request_time = time.monotonic()
            waiter = _AsyncScanWaiter(request_time, loop, future)
            self._async_waiters.append(waiter)
            self._request_scan_locked(request_time)
        try:
            return await asyncio.wait_for(
                future, timeout=_TABLE_WAIT_TIMEOUT_S
            )
        except TimeoutError:
            return _scan_process_table()
        finally:
            with self._cond, suppress(ValueError):
                self._async_waiters.remove(waiter)

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._last_demand_at = time.monotonic()
        self._stop = False
        self._thread = threading.Thread(
            target=self._run, name="nika-proc-snapshot", daemon=True
        )
        self._thread.start()

    def _request_scan_locked(self, request_time: float) -> None:
        pending = self._pending_request_at
        if pending is None or request_time < pending:
            self._pending_request_at = request_time
        self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while True:
                    if self._stop:
                        return
                    now = time.monotonic()
                    if self._pending_request_at is not None:
                        break
                    interval = (
                        self.burst_interval_s
                        if now < self._burst_until
                        else self.interval_s
                    )
                    wait = self._scan_started_at + interval - now
                    if wait <= 0:
                        if (
                            self._last_demand_at
                            and now - self._last_demand_at
                            > max(2.0, self.interval_s * 2.0)
                        ):
                            self._thread = None
                            return
                        break
                    self._cond.wait(timeout=wait)
                if self._stop:
                    return
                self._pending_request_at = None
                scan_started_at = time.monotonic()
            table = _scan_process_table(scan_started_at)
            memory = _read_system_memory()
            with self._cond:
                self._table = table
                self._memory = memory
                self._memory_failed = memory is None
                self._scan_started_at = scan_started_at
                ready = [
                    w
                    for w in self._async_waiters
                    if w.request_time <= scan_started_at
                ]
                if ready:
                    self._async_waiters = [
                        w
                        for w in self._async_waiters
                        if w.request_time > scan_started_at
                    ]
                for waiter in ready:
                    with suppress(RuntimeError):
                        waiter.loop.call_soon_threadsafe(
                            _set_future_result, waiter.future, table
                        )
                self._cond.notify_all()


_SAMPLER_LOCK = threading.Lock()
_SAMPLER: ProcessTableSampler | None = None


def _process_sampler() -> ProcessTableSampler:
    global _SAMPLER
    with _SAMPLER_LOCK:
        if _SAMPLER is None:
            _SAMPLER = ProcessTableSampler()
        return _SAMPLER


def reset_process_sampler(
    *,
    interval_s: float | None = None,
    burst_interval_s: float | None = None,
    burst_window_s: float | None = None,
) -> ProcessTableSampler:
    """Replace the shared sampler; returns the new one (tests/pinning)."""
    global _SAMPLER
    kwargs: dict[str, float] = {}
    if burst_interval_s is not None:
        kwargs["burst_interval_s"] = burst_interval_s
    if burst_window_s is not None:
        kwargs["burst_window_s"] = burst_window_s
    with _SAMPLER_LOCK:
        previous = _SAMPLER
        _SAMPLER = ProcessTableSampler(interval_s=interval_s, **kwargs)
        current = _SAMPLER
    if previous is not None:
        previous.stop()
    return current


def _stop_process_sampler() -> None:
    global _SAMPLER
    with _SAMPLER_LOCK:
        previous, _SAMPLER = _SAMPLER, None
    if previous is not None:
        previous.stop()


atexit.register(_stop_process_sampler)


def process_table(*, fresh: bool = False) -> ProcessTable:
    """Shared process table snapshot (blocking; refreshes when stale)."""
    if os.name == "nt":
        return _EMPTY_TABLE
    return _process_sampler().table_sync(fresh=fresh)


async def shared_process_table(*, fresh: bool = False) -> ProcessTable:
    """Async reader of the shared process table (no default-pool threads)."""
    if os.name == "nt":
        return _EMPTY_TABLE
    return await _process_sampler().table(fresh=fresh)


def system_memory_snapshot() -> SystemMemorySnapshot | None:
    """Latest host memory snapshot published by the shared sampler."""
    if os.name == "nt":
        return None
    return _process_sampler().memory()


def cached_system_memory() -> SystemMemorySnapshot | None:
    """Non-blocking host memory read (None until the first scan lands)."""
    if os.name == "nt":
        return None
    with _SAMPLER_LOCK:
        sampler = _SAMPLER
    if sampler is None:
        return None
    return sampler.cached_memory()


def memory_probe_state() -> Literal["pending", "ok", "failed"]:
    """Sampler host-memory probe status: pending, ok, or failed."""
    if os.name == "nt":
        return "failed"
    with _SAMPLER_LOCK:
        sampler = _SAMPLER
    if sampler is None:
        return "pending"
    return sampler.memory_probe_state()


def warm_process_sampler() -> None:
    """Ensure the shared sampler thread is running (never blocks)."""
    if os.name == "nt":
        return
    _process_sampler().warm()


def _leader_lstart_tokens(pgid: int) -> set[str]:
    out: set[str] = set()
    for ln in _run_ps(["-o", "stat=,lstart=", "-p", str(pgid)]):
        stat, _, lstart = ln.strip().partition(" ")
        if lstart.strip() and not stat.startswith("Z"):
            out.add(lstart.strip())
    return out


def posix_group_start_tokens(pgid: int) -> set[str]:
    """Return LC_ALL=C lstart tokens for non-zombie processes in pgid."""
    if os.name == "nt" or pgid <= 1:
        return set()
    scoped = _leader_lstart_tokens(pgid)
    if scoped:
        return scoped
    return process_table(fresh=True).pgid_lstart_tokens(pgid)


def _posix_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def posix_group_alive(
    pgid: int, started_token: str, *, table: ProcessTable | None = None
) -> bool:
    """True iff pgid exists and a non-empty started_token matches its lstart."""
    if os.name == "nt" or pgid <= 1 or not started_token:
        return False
    if not _posix_group_exists(pgid):
        return False
    if table is not None:
        return started_token in table.pgid_lstart_tokens(pgid)
    return started_token in posix_group_start_tokens(pgid)


def process_tree_snapshot(
    root_pid: int, *, extra_seeds: Iterable[int] = ()
) -> ProcessTreeSnapshot:
    """Public read-only snapshot of root_pid's process tree and PGID tokens."""
    if os.name == "nt":
        return _EMPTY_TREE
    return process_table().tree(root_pid, extra_seeds)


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
    table: ProcessTable,
    tracked_pgids: Mapping[int, str],
    already_killed: Mapping[int, str],
    root_pid: int,
) -> None:
    own_pgid = os.getpgrp()
    for pgid, token in tracked_pgids.items():
        if pgid <= 1 or pgid in (root_pid, own_pgid) or pgid in already_killed:
            continue
        if posix_group_alive(pgid, token, table=table):
            sub = table.tree(pgid)
            _sigkill_root(pgid)
            _sigkill_descendants(sub, pgid)


def kill_process_tree(
    root_pid: int, *, tracked_pgids: Mapping[int, str] | None = None
) -> None:
    """Snapshot PPID links, SIGKILL root group first, then descendants/tracked."""
    if os.name == "nt":
        return
    table = process_table(fresh=True)
    killed: Mapping[int, str] = {}
    if root_pid > 1 and root_pid not in (os.getpid(), os.getpgrp()):
        snap = table.tree(root_pid)
        _sigkill_root(root_pid)
        _sigkill_descendants(snap, root_pid)
        killed = snap.pgid_tokens
    if tracked_pgids:
        _kill_tracked_pgids(table, tracked_pgids, killed, root_pid)


@asynccontextmanager
async def track_descendant_pgids(
    proc: asyncio.subprocess.Process,
    on_pgids: Callable[[Mapping[int, str]], Awaitable[None]] | None = None,
) -> AsyncIterator[dict[int, str]]:
    """Record descendant PGIDs (incl. setsid escapees) from the shared table.

    The first snapshot is taken immediately on entry (no warmup delay) and
    the shared sampler then bursts at a bounded global cadence, so an escapee
    is observed whenever its PPID link survives at least one scan. Residual
    boundary: a middle process that forks a ``setsid`` child and exits before
    any snapshot enumerates the table leaves the child reparented to PID 1,
    which no portable kernel API here can attribute (macOS rejects
    ``NOTE_TRACK`` with ENOTSUP; Linux child-subreaper would not say which
    job owns the orphan). Later polls only read the shared snapshot.
    """
    tracked: dict[int, str] = {}
    if os.name == "nt":
        yield tracked
        return

    sampler = _process_sampler()
    sampler.request_burst()

    async def _absorb(table: ProcessTable) -> None:
        new = {
            pgid: tok
            for pgid, tok in table.tree(proc.pid).pgid_tokens.items()
            if tok and pgid != proc.pid and pgid not in tracked
        }
        if new:
            tracked.update(new)
            if on_pgids is not None:
                await on_pgids(new)

    await _absorb(await sampler.table(fresh=True))

    async def _poll() -> None:
        burst_deadline = time.monotonic() + _SNAPSHOT_BURST_WINDOW_S
        while proc.returncode is None:
            interval = (
                _TRACK_READ_BURST_S
                if time.monotonic() < burst_deadline
                else _TREE_TRACK_POLL_SECONDS
            )
            await asyncio.sleep(interval)
            if proc.returncode is not None:
                return
            cached = sampler.latest()
            if cached is not None:
                await _absorb(cached)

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

class MemoryLeaseLike(Protocol):
    """Structural type of a memory-gate lease bound to a process tree."""

    def bind(
        self,
        *,
        root_pid: int | None,
        kill: Callable[[], None] | None,
    ) -> None: ...


@dataclass
class _MemoryAbort:
    """Shared signal for per-tree RSS limit breaches and pressure kills."""

    event: asyncio.Event
    reason: str = ""
    observed_rss_mb: float = 0.0


def _request_memory_abort(abort: _MemoryAbort, reason: str) -> None:
    if not abort.event.is_set():
        abort.reason = abort.reason or reason
        abort.event.set()


async def _watch_tree_rss(
    proc: asyncio.subprocess.Process,
    tracked_pgids: Mapping[int, str],
    limit_mb: float | None,
    abort: _MemoryAbort,
) -> None:
    if os.name == "nt":
        return
    while proc.returncode is None and not abort.event.is_set():
        await asyncio.sleep(_RSS_WATCH_POLL_SECONDS)
        if proc.returncode is not None:
            return
        table = await shared_process_table()
        snap = table.tree(proc.pid, extra_seeds=tuple(tracked_pgids))
        abort.observed_rss_mb = snap.rss_mb
        if limit_mb is not None and snap.rss_mb > limit_mb:
            _request_memory_abort(abort, "limit")
            return


async def _wait_for_completion(
    comm: asyncio.Task[tuple[_CapturedPipe, _CapturedPipe, int]],
    cancel: asyncio.Event | None,
    cancel_task: asyncio.Task[bool] | None,
    abort_task: asyncio.Task[bool] | None,
    max_seconds: float,
) -> _WaitStatus:
    if cancel_task is None and abort_task is None:
        try:
            await asyncio.wait_for(asyncio.shield(comm), timeout=max_seconds)
        except TimeoutError:
            return "timeout"
        return "done"
    waiters: set[asyncio.Task[object]] = {comm}
    if cancel_task is not None:
        waiters.add(cancel_task)
    if abort_task is not None:
        waiters.add(abort_task)
    done, _ = await asyncio.wait(
        waiters, timeout=max_seconds, return_when=asyncio.FIRST_COMPLETED
    )
    if abort_task is not None and abort_task in done:
        return "memory"
    if cancel_task is not None and cancel_task in done:
        return "cancelled"
    if cancel is not None and cancel.is_set():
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
    abort: _MemoryAbort | None,
) -> BoundedProcessResult:
    cancel_task = (
        asyncio.create_task(cancel.wait()) if cancel is not None else None
    )
    abort_task = (
        asyncio.create_task(abort.event.wait()) if abort is not None else None
    )
    try:
        if on_start is not None:
            await on_start(proc)
        status = await _wait_for_completion(
            comm, cancel, cancel_task, abort_task, max_seconds
        )
        if status != "done":
            await _kill_and_reap(proc, comm, tracked_pgids)
            return BoundedProcessResult(
                returncode=None,
                stdout="",
                stderr="",
                timed_out=status == "timeout",
                cancelled=status == "cancelled",
                memory_exceeded=status == "memory",
                observed_rss_mb=(
                    abort.observed_rss_mb
                    if abort is not None and status == "memory"
                    else 0.0
                ),
                memory_kill_reason=(
                    abort.reason
                    if abort is not None and status == "memory"
                    else ""
                ),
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
    finally:
        # Failure paths are killed + reaped once by run_bounded_process so a
        # cancelled cleanup can never issue a duplicate killpg.
        for task in (cancel_task, abort_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


async def _await_uninterruptible(task: asyncio.Task[Any]) -> None:
    """Wait for a cleanup task even if the caller keeps being cancelled."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:  # noqa: BLE001
            logger.warning("Process cleanup failed", exc_info=True)
            return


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
    rss_limit_mb: float | None = None,
    memory_lease: MemoryLeaseLike | None = None,
    on_start: Callable[[asyncio.subprocess.Process], Awaitable[None]]
    | None = None,
    on_finish: Callable[[BoundedProcessResult | None], Awaitable[None]]
    | None = None,
    on_pgids: Callable[[Mapping[int, str]], Awaitable[None]] | None = None,
) -> BoundedProcessResult:
    """Run a process with capped pipes and kill its process tree on early exit.

    ``rss_limit_mb`` arms a whole-tree RSS fuse watched from the shared
    process table; ``memory_lease`` (when given) is bound so the global
    memory gate can pressure-kill this tree.
    """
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
    watch_memory = os.name != "nt" and (
        rss_limit_mb is not None or memory_lease is not None
    )
    abort = _MemoryAbort(asyncio.Event()) if watch_memory else None
    result: BoundedProcessResult | None = None
    tracked: dict[int, str] = {}
    try:
        async with track_descendant_pgids(proc, on_pgids) as live_tracked:
            tracked = live_tracked
            if abort is not None and memory_lease is not None:
                _bind_lease(
                    memory_lease,
                    proc.pid,
                    tracked,
                    abort,
                    asyncio.get_running_loop(),
                )
            watch = (
                asyncio.create_task(
                    _watch_tree_rss(proc, tracked, rss_limit_mb, abort)
                )
                if abort is not None
                else None
            )
            try:
                result = await _drive_process(
                    proc,
                    comm,
                    max_seconds=max_seconds,
                    cancel=cancel,
                    on_start=on_start,
                    tracked_pgids=tracked,
                    abort=abort,
                )
            finally:
                if watch is not None:
                    watch.cancel()
                    with suppress(asyncio.CancelledError):
                        await watch
        return result
    except BaseException:
        # Cancellation or failure anywhere after spawn (including the first
        # snapshot await and the output collectors) must still kill + reap the
        # whole tree and leave no dangling asyncio tasks.
        cleanup = asyncio.create_task(
            _kill_and_reap(proc, comm, tracked)
        )
        await _await_uninterruptible(cleanup)
        raise
    finally:
        if on_finish is not None:
            await on_finish(result)


def _bind_lease(
    lease: MemoryLeaseLike,
    root_pid: int,
    tracked_pgids: Mapping[int, str],
    abort: _MemoryAbort,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """Bind a memory-gate lease so pressure kills this whole tree."""

    def _pressure_kill() -> None:
        kill_process_tree(root_pid, tracked_pgids=dict(tracked_pgids))
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(
                _request_memory_abort, abort, "pressure"
            )

    lease.bind(root_pid=root_pid, kill=_pressure_kill)
