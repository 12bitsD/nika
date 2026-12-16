"""Startup recovery of FAILED/INTERRUPTED async peer_reply wake turns."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from pathlib import Path
from typing import Any

from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelProvider,
    ModelResponse,
    ProviderError,
    SQLiteEventStore,
    TurnOutcome,
)

from nika.contracts import ReplyKind, ReplyTarget, TaskKind, TaskStatus
from nika.db import MAX_ASYNC_WAKE_RETRIES, NikaLedger
from nika.events import OutputEventBus
from nika.feishu import RecordedFeishuTransport
from nika.ledger_records import SCHEMA_VERSION, ChildTaskSpec, TaskRecord
from nika.packs import SpecialistPack
from nika.scheduler import NikaScheduler, SchedulerDeps
from nika.tools import NikaToolRuntime

MAX_WAKE_FAILURES = MAX_ASYNC_WAKE_RETRIES + 1


class _ScriptedProvider(ModelProvider):
    def __init__(self, outcomes: list[str]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0
        self.wake_prompts = 0

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        self.calls += 1
        if any(
            "peer_reply_" in (m.content or "") for m in request.messages
        ):
            self.wake_prompts += 1
        outcome = (
            self.outcomes.pop(0) if self.outcomes else "ok"
        )
        if outcome == "fail":
            raise ProviderError("simulated llm outage", retryable=False)
        return ModelResponse(content="ack", finish_reason=FinishReason.STOP)


def _packs() -> dict[Any, SpecialistPack]:
    from nextloop import LoopConfig

    cfg = LoopConfig(system_prompt="test pack")
    return {
        role: SpecialistPack(
            specialist=role,
            tools=frozenset(),
            skills=(),
            loop_config=cfg,
        )
        for role in ("main", "coder")
    }


def _make_scheduler(
    store: SQLiteEventStore, ledger: NikaLedger, provider: ModelProvider
) -> NikaScheduler:
    return NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=NikaToolRuntime(),
            packs=_packs(),
            feishu_transport=RecordedFeishuTransport(),
            event_bus=OutputEventBus(ledger),
        )
    )


async def _seed_settled_async_child(
    ledger: NikaLedger, tk: str
) -> tuple[TaskRecord, TaskRecord]:
    parent = await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id="ev_parent",
            origin_call_id=None,
            thread_key=tk,
            kind=TaskKind.INGRESS,
            specialist="main",
            depth=0,
            prompt="boss",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    await ledger.mark_task_running(parent.task_id)
    await ledger.settle_delivered(parent.task_id, "fm_parent", "queued")
    child = await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=parent.task_id,
            origin_event_id="ev_parent",
            origin_call_id="call_async_1",
            thread_key=tk,
            kind=TaskKind.DISPATCH,
            specialist="coder",
            depth=0,
            prompt="async child work",
            async_wait=True,
        )
    )
    await ledger.mark_task_running(child.task_id)
    await ledger.settle_delivered(child.task_id, "fm_child", "child done")
    return parent, child


async def _wake_row(ledger: NikaLedger, tk: str) -> TaskRecord:
    wakes = [
        t
        for t in await ledger.list_tasks_for_thread(tk)
        if str(t.origin_call_id or "").startswith("peer_reply_")
    ]
    assert len(wakes) == 1
    return wakes[0]


async def _boot_and_drain(
    store: SQLiteEventStore, ledger: NikaLedger, provider: ModelProvider
) -> None:
    sched = _make_scheduler(store, ledger, provider)
    try:
        await sched.recover()
        await asyncio.wait_for(sched.drain(), timeout=5.0)
    finally:
        await sched.close()


async def _assert_exhausted_terminal(
    store: SQLiteEventStore,
    ledger: NikaLedger,
    provider: _ScriptedProvider,
    tk: str,
) -> None:
    exhausted = await _wake_row(ledger, tk)
    assert "retry" in (exhausted.summary or "").lower()
    events = await ledger.list_output_events(tk, limit=200)
    reasons = [str(e.payload.get("reason", "")) for e in events]
    assert "async_wake_retry_exhausted" in reasons
    calls_before = provider.calls
    await _boot_and_drain(store, ledger, provider)
    assert provider.calls == calls_before
    assert (await _wake_row(ledger, tk)).status.value == "failed"


async def test_failed_wake_recovers_until_retry_cap_then_stops(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wake_cap.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    provider = _ScriptedProvider(["fail"] * 10)
    try:
        tk = "web:wake_cap"
        _, child = await _seed_settled_async_child(ledger, tk)
        for attempt in range(1, MAX_WAKE_FAILURES + 1):
            await _boot_and_drain(store, ledger, provider)
            wake = await _wake_row(ledger, tk)
            fresh_child = await ledger.get_task(child.task_id)
            assert fresh_child is not None
            assert wake.status.value == "failed"
            assert wake.wake_retries == attempt
            if attempt < MAX_WAKE_FAILURES:
                assert fresh_child.reply_delivered_at is None
                pending = await ledger.list_unwoken_detached_children()
                assert [c.task_id for c, _ in pending] == [child.task_id]
            else:
                assert fresh_child.reply_delivered_at is not None
                assert await ledger.list_unwoken_detached_children() == ()

        await _assert_exhausted_terminal(store, ledger, provider, tk)
    finally:
        await ledger.close()


async def test_failed_wake_recovers_and_delivers_once_on_retry(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wake_ok.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    provider = _ScriptedProvider(["fail", "ok"])
    try:
        tk = "web:wake_ok"
        await _seed_settled_async_child(ledger, tk)
        await _boot_and_drain(store, ledger, provider)
        assert (await _wake_row(ledger, tk)).status.value == "failed"
        await _boot_and_drain(store, ledger, provider)
        wake = await _wake_row(ledger, tk)
        assert wake.status.value == "done"
        assert provider.calls == 2
        await _boot_and_drain(store, ledger, provider)
        assert provider.calls == 2
    finally:
        await ledger.close()


async def test_crashed_running_wake_is_interrupted_and_requeued(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wake_crash.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    provider = _ScriptedProvider(["ok"])
    try:
        tk = "web:wake_crash"
        _, child = await _seed_settled_async_child(ledger, tk)
        wake = await ledger.create_async_reply_wake(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id=None,
                origin_call_id=f"peer_reply_{child.task_id}",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="main",
                depth=1,
                prompt="wake",
            )
        )
        assert wake is not None
        await ledger.mark_task_running(wake.task_id)
        await _boot_and_drain(store, ledger, provider)
        settled = await _wake_row(ledger, tk)
        assert settled.status.value == "done"
        assert provider.calls == 1
    finally:
        await ledger.close()


async def test_user_stopped_wake_is_never_requeued(tmp_path: Path) -> None:
    db_path = tmp_path / "wake_stopped.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    provider = _ScriptedProvider(["ok"])
    try:
        tk = "web:wake_stopped"
        _, child = await _seed_settled_async_child(ledger, tk)
        wake = await ledger.create_async_reply_wake(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id=None,
                origin_call_id=f"peer_reply_{child.task_id}",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="main",
                depth=1,
                prompt="wake",
            )
        )
        assert wake is not None
        await ledger.mark_task_running(wake.task_id)
        await ledger.set_task_status(
            wake.task_id,
            wake.status.INTERRUPTED,
            stop_reason="user_stopped",
        )
        await _boot_and_drain(store, ledger, provider)
        assert provider.calls == 0
        assert await ledger.list_unwoken_detached_children() == ()
    finally:
        await ledger.close()


def test_v18_to_v19_migration_adds_wake_retries_idempotently(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "mig19.db"
    ledger = NikaLedger(db_path)
    asyncio.run(ledger.close())
    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute("ALTER TABLE tasks DROP COLUMN wake_retries")
        raw.execute("PRAGMA user_version = 18")
        raw.commit()
    finally:
        raw.close()

    async def _verify() -> None:
        for _ in range(2):
            upgraded = NikaLedger(db_path)
            try:
                ver = upgraded._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                assert ver == SCHEMA_VERSION and SCHEMA_VERSION >= 19
                cols = {
                    str(r[1])
                    for r in upgraded._conn.execute(
                        "PRAGMA table_info(tasks)"
                    )
                }
                assert "wake_retries" in cols
            finally:
                await upgraded.close()

    asyncio.run(_verify())


async def test_failed_wake_retries_in_live_process_without_restart(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wake_live.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    provider = _ScriptedProvider(["fail", "ok"])
    sched = _make_scheduler(store, ledger, provider)
    sched._wake_retry_initial_delay = 0.01
    try:
        tk = "web:wake_live"
        await _seed_settled_async_child(ledger, tk)
        await sched.recover()
        for _ in range(100):
            await asyncio.wait_for(sched.drain(), timeout=2.0)
            wake = await _wake_row(ledger, tk)
            if wake.status.value == "done":
                break
            await asyncio.sleep(0.01)
        wake = await _wake_row(ledger, tk)
        assert provider.calls == 2, "live process never retried failed wake"
        assert wake.status.value == "done"
        assert wake.wake_retries == 1
    finally:
        await sched.close()
        await ledger.close()


async def test_consecutive_interrupted_wakes_hit_persistent_cap(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wake_crash_cap.db"
    ledger = NikaLedger(db_path)
    provider = _ScriptedProvider(["ok"] * 10)
    try:
        tk = "web:wake_crash_cap"
        _, child = await _seed_settled_async_child(ledger, tk)
        wake = await ledger.create_async_reply_wake(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id=None,
                origin_call_id=f"peer_reply_{child.task_id}",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="main",
                depth=1,
                prompt="wake",
            )
        )
        assert wake is not None
        spec = ChildTaskSpec(
            parent_task_id=child.task_id,
            origin_event_id=None,
            origin_call_id=f"peer_reply_{child.task_id}",
            thread_key=tk,
            kind=TaskKind.DISPATCH,
            specialist="main",
            depth=1,
            prompt="wake",
        )
        from nika.contracts import TaskStatus

        for attempt in range(1, MAX_WAKE_FAILURES + 1):
            await ledger.mark_task_running(wake.task_id)
            await ledger.set_task_status(wake.task_id, TaskStatus.INTERRUPTED)
            current = await ledger.get_task(wake.task_id)
            assert current is not None
            assert current.wake_retries == attempt
            requeued = await ledger.create_async_reply_wake(spec)
            if attempt < MAX_WAKE_FAILURES:
                assert requeued is not None
                assert requeued.status == TaskStatus.QUEUED
            else:
                assert requeued is None
        final = await ledger.get_task(wake.task_id)
        assert final is not None
        assert final.status.value == "failed"
        assert final.wake_retries == MAX_WAKE_FAILURES
        assert await ledger.list_unwoken_detached_children() == ()
        assert provider.calls == 0
    finally:
        await ledger.close()


async def test_concurrent_wake_retry_kicks_share_single_pump_and_wake(
    tmp_path: Path,
) -> None:
    """Repeated concurrent _kick_wake_retry() calls plus startup recovery must
    share one singleton backoff pump and never duplicate the wake row/run."""
    db_path = tmp_path / "wake_kick_dedup.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    provider = _ScriptedProvider(["fail", "ok"])
    sched = _make_scheduler(store, ledger, provider)
    sched._wake_retry_initial_delay = 0.02
    try:
        tk = "web:wake_kick_dedup"
        await _seed_settled_async_child(ledger, tk)
        for _ in range(8):
            sched._kick_wake_retry()
        pump = sched._wake_retry_task
        for _ in range(8):
            sched._kick_wake_retry()
        assert pump is not None and sched._wake_retry_task is pump
        await sched.recover()
        for _ in range(100):
            await sched.drain()
            wake = await _wake_row(ledger, tk)
            if wake.status.value == "done":
                break
            await asyncio.sleep(0.01)
        wake = await _wake_row(ledger, tk)
        rows = await ledger._read_fast(
            lambda conn: conn.execute(
                "SELECT COUNT(*) FROM tasks "
                "WHERE origin_call_id LIKE 'peer_reply_%'"
            ).fetchone()[0]
        )
        assert provider.calls == 2
        assert rows == 1
        assert wake.status.value == "done"
        assert wake.wake_retries == 1
    finally:
        await sched.close()
        await ledger.close()


async def test_resume_interrupted_wake_marks_delivered_and_consumes_budget(
    tmp_path: Path,
) -> None:
    """Clicking resume after an interrupted peer_reply_ wake must not leave
    the retry pump eligible to double-run main or bypass wake_retries."""
    db_path = tmp_path / "wake_resume.db"
    ledger = NikaLedger(db_path)
    try:
        tk = "web:wake_resume"
        _parent, child = await _seed_settled_async_child(ledger, tk)
        wake = await ledger.create_async_reply_wake(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id="ev_parent",
                origin_call_id=f"peer_reply_{child.task_id}",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="main",
                depth=0,
                prompt="wake main",
            )
        )
        assert wake is not None
        await ledger.mark_task_running(wake.task_id)
        await ledger.set_task_status(wake.task_id, TaskStatus.INTERRUPTED)
        before_child = await ledger.get_task(child.task_id)
        assert before_child is not None

        res = await ledger.resume_interrupted_task(tk)
        assert res is not None

        after_wake = await ledger.get_task(wake.task_id)
        after_child = await ledger.get_task(child.task_id)
        assert after_wake is not None and after_child is not None
        assert after_wake.status.value in ("queued", "running")
        assert after_wake.wake_retries == 1, after_wake.wake_retries
        assert res.task_id == wake.task_id
        assert after_child.reply_delivered_at is not None
        assert await ledger.list_unwoken_detached_children() == ()
    finally:
        await ledger.close()


async def test_wake_loop_run_crash_schedules_live_budgeted_retry(
    tmp_path: Path,
) -> None:
    """Unhandled RuntimeError inside _loop.run during a wake must still start
    the live wake retry pump (and report when the budget is exhausted)."""
    db_path = tmp_path / "wake_crash.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    provider = _ScriptedProvider(["ok", "ok"])
    sched = _make_scheduler(store, ledger, provider)
    sched._deps.event_bus = bus
    sched._wake_retry_initial_delay = 0.01
    orig_run = sched._loop.run
    crashes = {"n": 0}

    async def _crash_first(ctx: Any) -> TurnOutcome:
        if "peer_reply_" in str(ctx.input_id) and crashes["n"] < 1:
            crashes["n"] += 1
            raise RuntimeError("injected loop crash")
        return await orig_run(ctx)

    from typing import cast
    cast(Any, sched._loop).run = _crash_first
    try:
        tk = "web:wake_crash"
        _parent, child = await _seed_settled_async_child(ledger, tk)
        await sched.recover()
        for _ in range(60):
            with contextlib.suppress(RuntimeError):
                await asyncio.wait_for(sched.drain(), timeout=2.0)
            wake = await _wake_row(ledger, tk)
            if wake.status.value == "done" and crashes["n"] >= 1:
                break
            await asyncio.sleep(0.02)
        wake = await _wake_row(ledger, tk)
        assert crashes["n"] == 1
        assert wake.status.value == "done", (
            "live process never retried the crashed wake!",
            wake.status,
            wake.wake_retries,
        )
        assert wake.wake_retries == 1
        assert provider.wake_prompts >= 1
    finally:
        await sched.close()
        await ledger.close()


async def test_resume_interrupted_wake_no_double_count_or_budget_bypass(
    tmp_path: Path,
) -> None:
    """Interrupting via real set_task_status(INTERRUPTED) consumes 1 retry;
    resume must not double-count, must keep budget ownership when resuming,
    and must not spawn an unbudgeted ingress once retries are exhausted."""
    db_path = tmp_path / "wake_budget_resume.db"
    ledger = NikaLedger(db_path)
    try:
        tk = "web:wake_budget_resume"
        _parent, child = await _seed_settled_async_child(ledger, tk)
        wake = await ledger.create_async_reply_wake(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id="ev_parent",
                origin_call_id=f"peer_reply_{child.task_id}",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="main",
                depth=0,
                prompt="wake main",
            )
        )
        assert wake is not None
        await ledger.mark_task_running(wake.task_id)
        assert await ledger.set_task_status(
            wake.task_id, TaskStatus.INTERRUPTED
        )
        after_int = await ledger.get_task(wake.task_id)
        assert after_int is not None and after_int.wake_retries == 1

        # Within budget: resume keeps wake budget ownership and does not +1 again.
        resumed = await ledger.resume_interrupted_task(tk)
        assert resumed is not None, "resume within budget must enqueue a turn"
        mid = await ledger.get_task(wake.task_id)
        assert mid is not None
        assert mid.wake_retries == 1, f"double counted: {mid.wake_retries}"
        assert (
            str(resumed.origin_call_id or "") == f"peer_reply_{child.task_id}"
        )
        assert await ledger.list_unwoken_detached_children() == ()

        # Exhaust budget via real status transitions.
        for _ in range(MAX_ASYNC_WAKE_RETRIES - 1):
            assert await ledger.set_task_status(
                resumed.task_id, TaskStatus.QUEUED
            )
            assert await ledger.set_task_status(
                resumed.task_id, TaskStatus.RUNNING
            )
            assert await ledger.set_task_status(
                resumed.task_id, TaskStatus.FAILED
            )
        assert await ledger.set_task_status(resumed.task_id, TaskStatus.QUEUED)
        assert await ledger.set_task_status(resumed.task_id, TaskStatus.RUNNING)
        assert await ledger.set_task_status(
            resumed.task_id, TaskStatus.INTERRUPTED
        )
        exhausted = await ledger.get_task(resumed.task_id)
        assert exhausted is not None
        assert exhausted.wake_retries == MAX_ASYNC_WAKE_RETRIES + 1

        before_ids = {t.task_id for t in await ledger.list_tasks_for_thread(tk)}
        blocked = await ledger.resume_interrupted_task(tk)
        after_ids = {t.task_id for t in await ledger.list_tasks_for_thread(tk)}
        assert blocked is None, (
            "exhausted wake must not bypass budget via resume!"
        )
        assert after_ids == before_ids, "resume spawned an unbudgeted ingress!"
        final = await ledger.get_task(resumed.task_id)
        assert final is not None
        assert final.wake_retries == MAX_ASYNC_WAKE_RETRIES + 1
        assert await ledger.list_unwoken_detached_children() == ()
    finally:
        await ledger.close()
