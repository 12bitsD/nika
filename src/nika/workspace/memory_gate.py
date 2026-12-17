"""Global memory admission gate and RSS limits for local task trees.

Foreground bash and detached local jobs reserve budget from one shared FIFO
ledger before spawning: usable budget is total physical memory minus a
desktop reserve minus the main process. Admission pauses while host
available memory drops under the pressure threshold and the gate then
pressure-kills the largest admitted task tree. Every reservation is held by
a ``MemoryLease`` released in ``finally`` by exit, timeout, cancel, or kill.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field

from nika import proc as _proc

DEFAULT_JOB_RSS_LIMIT_MB = 2048.0
DEFAULT_DESKTOP_RESERVE_MB = 4096.0
DEFAULT_TASK_QUOTA_MB = 1536.0
DEFAULT_PRESSURE_FREE_PCT = 5.0
DEFAULT_ADMISSION_TIMEOUT_S = 120.0
# Fail-safe cap used while the host memory probe is still warming up or when
# it is unavailable by design (Windows): at most one default task at a time.
DEFAULT_CONSERVATIVE_BUDGET_MB = 2048.0
_PRESSURE_POLL_SECONDS = 1.0

logger = logging.getLogger(__name__)


class MemoryAdmissionError(RuntimeError):
    """Raised when a task cannot obtain global memory budget in time."""


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def job_rss_limit_mb() -> float | None:
    """Return NIKA_JOB_RSS_LIMIT_MB in MiB, or None when disabled (<= 0)."""
    raw = os.environ.get("NIKA_JOB_RSS_LIMIT_MB", "").strip()
    if not raw:
        return DEFAULT_JOB_RSS_LIMIT_MB
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_JOB_RSS_LIMIT_MB
    return value if value > 0 else None


def task_quota_mb(rss_limit_mb: float | None = None) -> float:
    """Per-task admission reservation, capped by the per-tree RSS limit."""
    quota = _env_float("NIKA_JOB_MEMORY_QUOTA_MB", DEFAULT_TASK_QUOTA_MB)
    if quota <= 0:
        quota = DEFAULT_TASK_QUOTA_MB
    if rss_limit_mb is not None:
        return min(quota, rss_limit_mb)
    return quota


def desktop_reserve_mb() -> float:
    value = _env_float(
        "NIKA_DESKTOP_MEMORY_RESERVE_MB", DEFAULT_DESKTOP_RESERVE_MB
    )
    return max(0.0, value)


def pressure_free_pct() -> float:
    value = _env_float(
        "NIKA_MEMORY_PRESSURE_FREE_PCT", DEFAULT_PRESSURE_FREE_PCT
    )
    return min(100.0, max(0.0, value))


def admission_timeout_s() -> float:
    value = _env_float(
        "NIKA_MEMORY_ADMISSION_TIMEOUT_S", DEFAULT_ADMISSION_TIMEOUT_S
    )
    return value if value > 0 else DEFAULT_ADMISSION_TIMEOUT_S


def main_process_rss_mb() -> float:
    """Resident memory of this harness process without blocking on a scan."""
    try:
        import resource
    except ImportError:  # Windows: no resource module, no probe cost
        return 0.0
    usage = resource.getrusage(resource.RUSAGE_SELF)
    divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
    return float(usage.ru_maxrss) / divisor


@dataclass
class MemoryLease:
    """One admitted task's reservation; ``release`` is idempotent."""

    holder_id: str
    reserved_mb: float
    _gate: MemoryGate | None = field(default=None, repr=False)
    _released: bool = False

    def bind(
        self,
        *,
        root_pid: int | None,
        kill: Callable[[], None] | None,
    ) -> None:
        if self._gate is not None and not self._released:
            self._gate.bind_holder(self.holder_id, root_pid=root_pid, kill=kill)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._gate is not None:
            self._gate.release(self.holder_id)


@dataclass
class GateSnapshot:
    """Observable ledger state (tests and diagnostics)."""

    usable_mb: float | None
    reserved_mb: float
    holders: int
    queued: int
    paused: bool
    available_pct: float | None


@dataclass
class _Holder:
    holder_id: str
    reserved_mb: float
    root_pid: int | None = None
    kill: Callable[[], None] | None = None
    pressure_killed: bool = False


@dataclass(eq=False)
class _Waiter:
    holder_id: str
    requested_mb: float
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[MemoryLease]
    root_pid: int | None = None
    kill: Callable[[], None] | None = None
    abandoned: bool = False


class MemoryGate:
    """FIFO admission ledger over usable host memory."""

    def __init__(
        self,
        *,
        total_mb_probe: Callable[[], float | None] | None = None,
        monitor_interval_s: float | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._holders: dict[str, _Holder] = {}
        self._waiters: deque[_Waiter] = deque()
        self._reserved_mb = 0.0
        self._paused = False
        self._probe_failed = False
        self._probe_generation = 0
        self._pressure_killed: set[str] = set()
        self._pressure_episode_killed = False
        self._total_mb_probe = total_mb_probe
        self._monitor_interval_s = monitor_interval_s
        self._monitor_thread: threading.Thread | None = None
        self._monitor_stop = threading.Event()

    # ---- host probes -------------------------------------------------

    def _system_memory(self) -> _proc.SystemMemorySnapshot | None:
        """Non-blocking cached host memory sample (sampler warms in background)."""
        return _proc.cached_system_memory()

    def available_pct(self) -> float | None:
        memory = self._system_memory()
        if memory is None or memory.total_mb <= 0:
            return None
        return memory.available_mb / memory.total_mb * 100.0

    def total_mb(self) -> float | None:
        if self._total_mb_probe is not None:
            return self._total_mb_probe()
        memory = self._system_memory()
        return memory.total_mb if memory is not None else None

    def usable_budget_mb(self) -> float | None:
        total = self.total_mb()
        if total is None or total <= 0:
            return None
        return max(0.0, total - desktop_reserve_mb() - main_process_rss_mb())

    def probe_failed(self) -> bool:
        """True when host memory probing is failing on a platform that has it."""
        if self._total_mb_probe is not None or os.name == "nt":
            return False
        if self._probe_failed:
            return True
        return _proc.memory_probe_state() == "failed"

    def under_pressure(self) -> bool:
        pct = self.available_pct()
        if pct is None:
            # Fail closed: unreadable host memory pauses new admissions.
            return self.probe_failed()
        return pct < pressure_free_pct()

    def snapshot(self) -> GateSnapshot:
        with self._lock:
            return GateSnapshot(
                usable_mb=self.usable_budget_mb(),
                reserved_mb=self._reserved_mb,
                holders=len(self._holders),
                queued=len(self._waiters),
                paused=self._paused,
                available_pct=self.available_pct(),
            )

    # ---- admission ---------------------------------------------------

    async def acquire(
        self,
        holder_id: str,
        *,
        mb: float | None = None,
        wait_seconds: float | None = None,
        root_pid: int | None = None,
        kill: Callable[[], None] | None = None,
    ) -> MemoryLease:
        request_mb = self._request_mb(mb)
        loop = asyncio.get_running_loop()
        wait_timeout = (
            admission_timeout_s() if wait_seconds is None else wait_seconds
        )
        _proc.warm_process_sampler()
        self._ensure_monitor()
        with self._lock:
            if holder_id in self._holders:
                raise ValueError(f"duplicate memory holder: {holder_id}")
            if not self._waiters and self._budget_allows_locked(request_mb):
                return self._register_locked(
                    _Holder(holder_id, request_mb, root_pid, kill)
                )
            waiter = _Waiter(
                holder_id=holder_id,
                requested_mb=request_mb,
                loop=loop,
                future=loop.create_future(),
                root_pid=root_pid,
                kill=kill,
            )
            self._waiters.append(waiter)
        try:
            return await asyncio.wait_for(
                asyncio.shield(waiter.future), timeout=wait_timeout
            )
        except TimeoutError as exc:
            self._abandon_waiter(waiter)
            raise MemoryAdmissionError(
                self._denial_message(holder_id, request_mb)
            ) from exc
        except BaseException:
            self._abandon_waiter(waiter)
            raise

    def adopt(
        self,
        holder_id: str,
        *,
        mb: float | None = None,
        root_pid: int | None = None,
        kill: Callable[[], None] | None = None,
    ) -> MemoryLease | None:
        """Register an already-running job without queueing (post-restart)."""
        request_mb = self._request_mb(mb)
        with self._lock:
            if holder_id in self._holders:
                return None
            return self._register_locked(
                _Holder(holder_id, request_mb, root_pid, kill)
            )

    def bind_holder(
        self,
        holder_id: str,
        *,
        root_pid: int | None,
        kill: Callable[[], None] | None,
    ) -> None:
        with self._lock:
            holder = self._holders.get(holder_id)
            if holder is None:
                return
            holder.root_pid = root_pid
            holder.kill = kill

    def release(self, holder_id: str) -> None:
        with self._lock:
            holder = self._holders.pop(holder_id, None)
            if holder is None:
                return
            self._pressure_killed.discard(holder_id)
            self._reserved_mb = round(
                sum(h.reserved_mb for h in self._holders.values()), 6
            )
            self._dispatch_locked()

    def pressure_killed(self, holder_id: str) -> bool:
        with self._lock:
            return holder_id in self._pressure_killed

    def forget_pressure_kill(self, holder_id: str) -> None:
        with self._lock:
            self._pressure_killed.discard(holder_id)

    def _request_mb(self, mb: float | None) -> float:
        if mb is None:
            return task_quota_mb(job_rss_limit_mb())
        return max(0.0, float(mb))

    def _register_locked(self, holder: _Holder) -> MemoryLease:
        self._holders[holder.holder_id] = holder
        self._reserved_mb = round(
            self._reserved_mb + holder.reserved_mb, 6
        )
        return MemoryLease(
            holder_id=holder.holder_id,
            reserved_mb=holder.reserved_mb,
            _gate=self,
        )

    def _budget_allows_locked(self, request_mb: float) -> bool:
        if self._paused or self.under_pressure():
            return False
        budget = self.usable_budget_mb()
        if budget is None:
            # Conservative fail-safe cap instead of an unbounded allowance.
            budget = DEFAULT_CONSERVATIVE_BUDGET_MB
        return self._reserved_mb + request_mb <= budget

    def _dispatch_locked(self) -> None:
        while self._waiters:
            waiter = self._waiters[0]
            if not self._budget_allows_locked(waiter.requested_mb):
                return
            self._waiters.popleft()
            holder = _Holder(
                waiter.holder_id,
                waiter.requested_mb,
                waiter.root_pid,
                waiter.kill,
            )
            lease = self._register_locked(holder)
            with suppress(RuntimeError):
                waiter.loop.call_soon_threadsafe(self._deliver, waiter, lease)

    def _deliver(self, waiter: _Waiter, lease: MemoryLease) -> None:
        if waiter.abandoned or waiter.future.done():
            lease.release()
            return
        waiter.future.set_result(lease)

    def _abandon_waiter(self, waiter: _Waiter) -> None:
        admitted: MemoryLease | None = None
        with self._lock:
            waiter.abandoned = True
            with suppress(ValueError):
                self._waiters.remove(waiter)
        if waiter.future.cancelled():
            return
        if waiter.future.done() and waiter.future.exception() is None:
            admitted = waiter.future.result()
        if admitted is not None:
            admitted.release()

    def _denial_message(self, holder_id: str, request_mb: float) -> str:
        budget = self.usable_budget_mb()
        pct = self.available_pct()
        with self._lock:
            reserved = self._reserved_mb
            queued = len(self._waiters)
            paused = self._paused
        probe_failed = self.probe_failed()
        pressure = pct is not None and pct < pressure_free_pct()
        if probe_failed or (paused and pct is None):
            reason = "host memory probe unavailable"
        elif pressure or paused:
            reason = "system memory pressure"
        else:
            reason = "global memory budget exhausted"
        budget_text = (
            f"{budget:g} MB"
            if budget is not None
            else f"conservative {DEFAULT_CONSERVATIVE_BUDGET_MB:g} MB"
        )
        return (
            f"memory admission denied for {holder_id}: {reason}; "
            f"requested {request_mb:g} MB, reserved {reserved:g} MB, "
            f"usable budget {budget_text}, queued {queued}"
        )

    # ---- pressure monitor -------------------------------------------

    def _ensure_monitor(self) -> None:
        with self._lock:
            if (
                self._monitor_thread is not None
                and self._monitor_thread.is_alive()
            ):
                return
            self._monitor_stop.clear()
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop,
                name="nika-memory-gate",
                daemon=True,
            )
            self._monitor_thread.start()

    def _monitor_loop(self) -> None:
        interval = (
            self._monitor_interval_s
            if self._monitor_interval_s is not None
            else _PRESSURE_POLL_SECONDS
        )
        while not self._monitor_stop.wait(interval):
            with suppress(Exception):
                self.check_pressure_once()
            with self._lock:
                idle = (
                    not self._holders
                    and not self._waiters
                    and not self._paused
                    and not self._probe_failed
                )
                if idle:
                    self._monitor_thread = None
                    return

    def stop(self) -> None:
        self._monitor_stop.set()
        with self._lock:
            thread, self._monitor_thread = self._monitor_thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def check_pressure_once(self) -> str | None:
        """Pause admission and kill the largest tree under memory pressure."""
        pct = self.available_pct()
        if pct is None:
            if self.probe_failed():
                with self._lock:
                    if not self._probe_failed:
                        logger.warning(
                            "Host memory probe failed; memory admission is "
                            "fail-closed (paused) until readings recover"
                        )
                    self._probe_failed = True
                    self._paused = True
            else:
                _proc.warm_process_sampler()
            return None
        with self._lock:
            self._probe_failed = False
        if pct >= pressure_free_pct():
            with self._lock:
                was_paused = self._paused
                self._paused = False
                self._pressure_episode_killed = False
                if was_paused:
                    self._dispatch_locked()
            return None
        victim: _Holder | None = None
        kill: Callable[[], None] | None = None
        with self._lock:
            self._paused = True
            first_kill = not self._pressure_episode_killed
        if not first_kill:
            return None
        # One kill per pressure episode; use a fresh table so a newly grown
        # tree (not a stale cached sample) is selected.
        table = _proc.process_table(fresh=True)
        with self._lock:
            self._pressure_episode_killed = True
            victim = self._largest_holder_locked(table)
            if (
                victim is not None
                and victim.kill is not None
                and not victim.pressure_killed
            ):
                victim.pressure_killed = True
                self._pressure_killed.add(victim.holder_id)
                kill = victim.kill
        if kill is None:
            return None
        with suppress(Exception):
            kill()
        return victim.holder_id if victim is not None else None

    def _largest_holder_locked(
        self, table: _proc.ProcessTable | None = None
    ) -> _Holder | None:
        if table is None:
            table = _proc.process_table()
        best: _Holder | None = None
        best_score = -1.0
        for holder in self._holders.values():
            if holder.kill is None or holder.pressure_killed:
                continue
            if holder.root_pid is not None:
                score = table.tree(holder.root_pid).rss_mb
            else:
                score = holder.reserved_mb
            if score > best_score:
                best, best_score = holder, score
        return best


_GATE_LOCK = threading.Lock()
_GATE: MemoryGate | None = None


def get_memory_gate() -> MemoryGate:
    """Process-wide admission gate shared by foreground and detached tasks."""
    global _GATE
    with _GATE_LOCK:
        if _GATE is None:
            _GATE = MemoryGate()
        return _GATE


def _reset_memory_gate(gate: MemoryGate | None = None) -> MemoryGate:
    """Replace the global gate (tests); stops the previous monitor thread."""
    global _GATE
    with _GATE_LOCK:
        previous = _GATE
        _GATE = gate if gate is not None else MemoryGate()
        current = _GATE
    if previous is not None and previous is not current:
        previous.stop()
    return current
