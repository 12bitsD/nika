"""Background task runners, per-session serial queues, and steer buffering."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from nextloop import AgentLoop

from .contracts import TaskKind, TaskStatus
from .db import NikaLedger
from .ledger_records import TaskRecord

TurnRunner = Callable[[TaskRecord, str | None], Awaitable[None]]
USER_STOP_REASON = "user_stop"
_OPEN_STATUSES = (TaskStatus.QUEUED, TaskStatus.RUNNING)


class RunQueue:
    """Owns background runners, per-session serial queues, and settle signals."""

    def __init__(
        self, ledger: NikaLedger, loop: AgentLoop, run_turn: TurnRunner
    ) -> None:
        self._ledger = ledger
        self._loop = loop
        self._run_turn = run_turn
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._failures: list[BaseException] = []
        self._session_runners: dict[str, asyncio.Task[None]] = {}
        self._settled_events: dict[str, set[asyncio.Event]] = {}
        self._pending_steers: dict[str, list[tuple[str, str]]] = {}

    def _on_session_done(
        self, session_id: str, done: asyncio.Task[None]
    ) -> None:
        self._bg_tasks.discard(done)
        if self._session_runners.get(session_id) is done:
            self._session_runners.pop(session_id, None)
        if done.cancelled():
            return
        exc = done.exception()
        if exc is not None and not isinstance(exc, asyncio.CancelledError):
            self._failures.append(exc)

    @property
    def active_tasks(self) -> tuple[asyncio.Task[None], ...]:
        return tuple(self._bg_tasks)

    def track(self, bg: asyncio.Task[None]) -> None:
        self._bg_tasks.add(bg)
        bg.add_done_callback(self._bg_tasks.discard)

    def ensure_session(self, session_id: str) -> asyncio.Task[None]:
        existing = self._session_runners.get(session_id)
        if existing is not None and not existing.done():
            return existing
        bg = asyncio.create_task(self._run_session(session_id))
        self._session_runners[session_id] = bg
        self._bg_tasks.add(bg)
        bg.add_done_callback(
            lambda done: self._on_session_done(session_id, done)
        )
        return bg

    async def _execute(self, task: TaskRecord, input_id: str) -> None:
        try:
            await self._run_turn(task, input_id)
        finally:
            self._pending_steers.pop(task.task_id, None)
            self.notify_settled(task.task_id)

    async def _run_session(self, session_id: str) -> None:
        errors: list[Exception] = []
        while True:
            nxt = await self._ledger.get_next_queued_session_task(session_id)
            if nxt is None or nxt.kind == TaskKind.CONSULT:
                break
            input_id = nxt.origin_call_id or nxt.origin_event_id or nxt.task_id
            try:
                await self._execute(nxt, input_id)
            except Exception as exc:
                await self._ledger.set_task_status(
                    nxt.task_id, TaskStatus.FAILED
                )
                self.notify_settled(nxt.task_id)
                errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Session queue turn failures", errors)

    def buffer_steer(
        self, task_id: str, *, input_id: str, text: str
    ) -> None:
        self._pending_steers.setdefault(task_id, []).append((input_id, text))

    def pop_steers(self, task_id: str) -> list[tuple[str, str]]:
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

    async def cancel_session(self, session_id: str) -> None:
        cancelled = await self._loop.cancel(session_id, USER_STOP_REASON)
        runner = self._session_runners.get(session_id)
        if not cancelled and runner is not None and not runner.done():
            runner.cancel()

    async def drain(self) -> None:
        while self._bg_tasks:
            pending = tuple(self._bg_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
            self._bg_tasks.difference_update(pending)
        failures, self._failures = self._failures, []
        if len(failures) == 1:
            raise failures[0]
        if failures:
            ordinary = [exc for exc in failures if isinstance(exc, Exception)]
            if len(ordinary) == len(failures):
                raise ExceptionGroup("Background task runners failed", ordinary)
            raise BaseExceptionGroup("Background task runners failed", failures)

    async def close(self) -> None:
        for bg in tuple(self._bg_tasks):
            bg.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
