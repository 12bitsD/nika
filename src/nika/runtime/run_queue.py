"""Background runners, per-session serial queues, and steer buffering."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable

from nextloop import AgentLoop

from nika.contracts import (
    TASK_EXECUTABLE_STATUSES,
    TaskKind,
    TaskStatus,
)
from nika.core.wish_mode import WISH_SPECIALIST
from nika.core.write_journal import FileWriteJournal
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import TaskRecord

logger = logging.getLogger(__name__)

# Bounded sweeps when cancelling runners + turns during shutdown: unwinding may
# spawn follow-up work (watchers, journal, indexing) that must not outlive it.
_CLOSE_SWEEP_ROUNDS = 4

TurnRunner = Callable[[TaskRecord, str | None], Awaitable[None]]
NextTask = Callable[[], Awaitable[TaskRecord | None]]
USER_STOP_REASON = "user_stop"
_OPEN_STATUSES = TASK_EXECUTABLE_STATUSES


def _queue_key(task: TaskRecord) -> str:
    if task.kind == TaskKind.CONSULT:
        return f"consult:{task.task_id}"
    return f"sess:{task.session_id}"


class RunQueue:
    """Serializes non-consult tasks per resident session across all roles."""

    def __init__(
        self,
        ledger: NikaLedger,
        loop: AgentLoop,
        run_turn: TurnRunner,
        *,
        journal: FileWriteJournal | None = None,
        on_task_failed: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._ledger = ledger
        self._loop = loop
        self._run_turn = run_turn
        self._journal = journal
        self._on_task_failed = on_task_failed
        self._superseded: set[str] = set()
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._failures: list[BaseException] = []
        self._runners: dict[str, asyncio.Task[None]] = {}
        self._wakes: dict[str, asyncio.Event] = {}
        self._settled_events: dict[str, set[asyncio.Event]] = {}
        self._pending_steers: dict[str, list[tuple[str, str]]] = {}
        self._prompt_drained: set[str] = set()
        self._drained_order: deque[str] = deque()
        self._executing: dict[str, tuple[str, asyncio.Task[None]]] = {}
        self._cancelled_ids: set[str] = set()
        self._cancelled_order: deque[str] = deque()
        # Set once close() starts: nothing may spawn new runners after that.
        # nextloop shields tool cleanup past the turn's cancellation, so a
        # dispatch tool can still finish its bookkeeping while we shut down;
        # the ledger row stays QUEUED for the next boot's recovery instead.
        self._closed = False

    def _on_runner_done(self, key: str, done: asyncio.Task[None]) -> None:
        self._bg_tasks.discard(done)
        if self._runners.get(key) is done:
            self._runners.pop(key, None)
        self._wakes.pop(key, None)
        if done.cancelled():
            return
        exc = done.exception()
        if exc is not None and not isinstance(exc, asyncio.CancelledError):
            self._failures.append(exc)

    @property
    def active_tasks(self) -> tuple[asyncio.Task[None], ...]:
        return tuple(self._bg_tasks)

    def track(self, bg: asyncio.Task[None]) -> None:
        if self._closed:
            bg.cancel()
            return
        self._bg_tasks.add(bg)
        bg.add_done_callback(self._bg_tasks.discard)

    def _make_fetcher(self, task: TaskRecord) -> NextTask:
        sid = task.session_id

        async def fetch_session() -> TaskRecord | None:
            return await self._ledger.get_next_queued_session_task(sid)

        return fetch_session

    def ensure_task(self, task: TaskRecord) -> asyncio.Task[None] | None:
        if self._closed:
            return None
        key = _queue_key(task)
        existing = self._runners.get(key)
        if existing is not None and not existing.done():
            wake = self._wakes.get(key)
            if wake is not None:
                wake.set()
            return existing
        wake = asyncio.Event()
        self._wakes[key] = wake
        bg = asyncio.create_task(
            self._run_queue(key, self._make_fetcher(task), wake)
        )
        self._runners[key] = bg
        self._bg_tasks.add(bg)
        bg.add_done_callback(lambda done: self._on_runner_done(key, done))
        return bg

    async def _execute(self, task: TaskRecord, input_id: str) -> None:
        try:
            await self._run_turn(task, input_id)
        finally:
            self.pop_steers(task.task_id)
            self.notify_settled(task.task_id)

    async def _settle_journal(self, task: TaskRecord) -> None:
        if self._journal is None:
            return
        task_id = task.task_id
        if task_id not in self._superseded:
            entries = self._journal.pop_entries(task_id)
            if (
                task.kind == TaskKind.CONSULT
                or str(task.specialist) == WISH_SPECIALIST
            ):
                return
            try:
                await self._ledger.archive_checkpoint(
                    thread_key=task.thread_key,
                    task_id=task_id,
                    entries=entries,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to archive checkpoint for %s: %s", task_id, exc
                )
            return
        self._superseded.discard(task_id)
        result = self._journal.rollback(task_id)
        if result.restored:
            logger.info(
                "Restored %d file(s) for superseded task %s",
                len(result.restored),
                task_id,
            )
        if result.conflicts:
            logger.warning(
                "Skipped externally modified file(s) for task %s: %s",
                task_id,
                result.conflicts,
            )

    async def _run_one(self, task: TaskRecord, errors: list[Exception]) -> None:
        input_id = task.origin_call_id or task.origin_event_id or task.task_id
        current = asyncio.current_task()
        if task.task_id in self._cancelled_ids:
            self._cancelled_ids.discard(task.task_id)
            await self._settle_journal(task)
            self.notify_settled(task.task_id)
            return
        exec_task = asyncio.create_task(self._execute(task, input_id))
        self._executing[task.task_id] = (task.session_id, exec_task)
        try:
            await exec_task
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > 0:
                raise
            if task.task_id not in self._cancelled_ids:
                await self._ledger.set_task_status(
                    task.task_id, TaskStatus.FAILED
                )
        except Exception as exc:
            await self._ledger.set_task_status(task.task_id, TaskStatus.FAILED)
            errors.append(exc)
        finally:
            self._executing.pop(task.task_id, None)
            self._cancelled_ids.discard(task.task_id)
            await self._settle_journal(task)
            self.notify_settled(task.task_id)
        after = await self._ledger.get_task(task.task_id)
        if after is not None and after.status == TaskStatus.QUEUED:
            await asyncio.sleep(0.001)
        if (
            after is not None
            and after.status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED)
            and self._on_task_failed is not None
        ):
            await self._on_task_failed(task.task_id)

    async def _drain_ready(
        self, fetch_next: NextTask, errors: list[Exception]
    ) -> None:
        while True:
            nxt = await fetch_next()
            if nxt is None or nxt.kind == TaskKind.CONSULT:
                return
            await self._run_one(nxt, errors)

    async def _run_queue(
        self, key: str, fetch_next: NextTask, wake: asyncio.Event
    ) -> None:
        errors: list[Exception] = []
        try:
            while True:
                wake.clear()
                await self._drain_ready(fetch_next, errors)
                if not wake.is_set():
                    break
        finally:
            if self._runners.get(key) is asyncio.current_task():
                self._runners.pop(key, None)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Session queue turn failures", errors)

    def buffer_steer(
        self, task_id: str, *, input_id: str, text: str
    ) -> bool:
        """Buffer only before initial prompt drain; False if already drained."""
        if task_id in self._prompt_drained:
            return False
        bucket = self._pending_steers.setdefault(task_id, [])
        if any(existing_id == input_id for existing_id, _ in bucket):
            return True
        bucket.append((input_id, text))
        return True

    def pop_steers(self, task_id: str) -> list[tuple[str, str]]:
        if task_id not in self._prompt_drained:
            self._prompt_drained.add(task_id)
            self._drained_order.append(task_id)
            if len(self._drained_order) > 4096:
                oldest = self._drained_order.popleft()
                self._prompt_drained.discard(oldest)
        return self._pending_steers.pop(task_id, [])

    def notify_settled(self, task_id: str) -> None:
        for ev in tuple(self._settled_events.get(task_id, ())):
            ev.set()

    def wake_all(self) -> None:
        for waiters in tuple(self._settled_events.values()):
            for ev in tuple(waiters):
                ev.set()

    async def wait_settled(self, task_id: str) -> TaskRecord | None:
        ev = asyncio.Event()
        waiters = self._settled_events.setdefault(task_id, set())
        waiters.add(ev)
        try:
            while True:
                t = await self._ledger.get_task(task_id)
                if t is None or t.status not in _OPEN_STATUSES:
                    return t
                await ev.wait()
                ev.clear()
        finally:
            bucket = self._settled_events.get(task_id)
            if bucket is not None:
                bucket.discard(ev)
                if not bucket:
                    self._settled_events.pop(task_id, None)

    def is_session_executing(self, session_id: str) -> bool:
        """True while any task coroutine for session_id is still unwinding."""
        return any(
            sid == session_id and not task.done()
            for sid, task in self._executing.values()
        )

    async def wait_exit(self, task_id: str, *, timeout_s: float = 5.0) -> bool:
        """Wait for a task's executing coroutine to unwind after cancellation."""
        entry = self._executing.get(task_id)
        if entry is None or entry[1].done():
            return True
        done, _ = await asyncio.wait((entry[1],), timeout=timeout_s)
        return bool(done)

    def _mark_cancelled(self, task_id: str) -> None:
        if task_id in self._cancelled_ids:
            return
        self._cancelled_ids.add(task_id)
        self._cancelled_order.append(task_id)
        while len(self._cancelled_order) > 512:
            self._cancelled_ids.discard(self._cancelled_order.popleft())

    async def cancel_task(
        self, task_id: str, *, session_id: str = ""
    ) -> None:
        """Cancel one task without killing a shared specialist runner."""
        self._mark_cancelled(task_id)
        entry = self._executing.get(task_id)
        if (
            entry is not None
            and not entry[1].done()
            and (not session_id or entry[0] == session_id)
        ):
            await self._loop.cancel(entry[0], USER_STOP_REASON)
            entry[1].cancel()
        self.notify_settled(task_id)

    async def drain(self) -> None:
        while self._bg_tasks:
            pending = tuple(self._bg_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
            self._bg_tasks.difference_update(pending)
        # Runner done-callbacks are scheduled via call_soon and may still be
        # queued even after gather() resumes; yield once so every callback
        # has recorded its exception into _failures before we drain them.
        await asyncio.sleep(0)
        failures, self._failures = self._failures, []
        if len(failures) == 1:
            raise failures[0]
        if failures:
            ordinary = [exc for exc in failures if isinstance(exc, Exception)]
            if len(ordinary) == len(failures):
                raise ExceptionGroup("Background task runners failed", ordinary)
            raise BaseExceptionGroup("Background task runners failed", failures)

    async def close(self) -> None:
        self._closed = True
        # Cancelling a runner also cancels the turn it awaits, but the runner
        # re-raises as soon as the cancellation lands: the turn coroutine is
        # still unwinding (delivery, journal, projections) when gather()
        # returns, and that unwinding spawns more background work. Sweep until
        # no runner and no turn is left, otherwise shutdown closes the store
        # under live work.
        for _ in range(_CLOSE_SWEEP_ROUNDS):
            turns = [
                task
                for _, task in tuple(self._executing.values())
                if not task.done()
            ]
            pending = [*tuple(self._bg_tasks), *turns]
            runners = tuple(self._bg_tasks)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self._bg_tasks.difference_update(runners)
            if not self._bg_tasks and not any(
                not task.done() for _, task in tuple(self._executing.values())
            ):
                break
        self._executing.clear()
