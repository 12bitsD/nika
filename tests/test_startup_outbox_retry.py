"""Startup recovery kicks the outbox backoff pump when sends are deferred."""

from __future__ import annotations

import asyncio
from pathlib import Path

from nextloop import (
    CandidateRequest,
    FinishReason,
    LoopConfig,
    ModelProvider,
    ModelResponse,
    SQLiteEventStore,
)

from nika.contracts import ReplyKind, ReplyTarget, TaskKind
from nika.db import NikaLedger
from nika.events import OutputEventBus
from nika.feishu import FeishuTransport
from nika.ledger_records import ChildTaskSpec
from nika.packs import SpecialistPack
from nika.scheduler import NikaScheduler, SchedulerDeps
from nika.tools import NikaToolRuntime


class _RateLimitedTransport(FeishuTransport):
    def __init__(self, *, rate_limited: bool) -> None:
        self.rate_limited = rate_limited
        self.attempts = 0
        self.sent: list[tuple[str, str]] = []
        self.retried = asyncio.Event()

    async def send_card(self, channel_id: str, text: str) -> str:
        self.attempts += 1
        if self.attempts >= 2:
            self.retried.set()
        if self.rate_limited:
            raise RuntimeError("429 Too Many Requests")
        self.sent.append((channel_id, text))
        return f"om_{len(self.sent)}"

    async def patch_card(self, card_id: str, text: str) -> None:
        del card_id, text

    async def reply_comment(
        self, doc_token: str, comment_id: str, text: str
    ) -> str:
        del doc_token, comment_id, text
        return ""


class _NoopProvider(ModelProvider):
    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(content="ok", finish_reason=FinishReason.STOP)


def _make_scheduler(
    store: SQLiteEventStore, ledger: NikaLedger, tx: FeishuTransport
) -> NikaScheduler:
    pack = SpecialistPack(
        specialist="main",
        tools=frozenset(),
        skills=(),
        loop_config=LoopConfig(system_prompt="test"),
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_NoopProvider(),
            runtime=NikaToolRuntime(),
            packs={"main": pack},
            feishu_transport=tx,
            event_bus=OutputEventBus(ledger),
        )
    )
    sched._outbox_retry_initial_delay = 0.02
    return sched


async def _seed_pending_outbox(ledger: NikaLedger, tk: str) -> str:
    task = await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id="ev_outbox",
            origin_call_id=None,
            thread_key=tk,
            kind=TaskKind.INGRESS,
            specialist="main",
            depth=0,
            prompt="hi",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_chat"),
        )
    )
    await ledger.mark_task_running(task.task_id)
    await ledger.settle_delivered(task.task_id, "om_seed", "hello boss")
    row = await ledger.ensure_outbox_intent(
        thread_key=tk,
        task_id=task.task_id,
        kind="final",
        idempotency_key=f"{task.task_id}:final:0",
        reply_target=task.reply_target,
        text="hello boss",
    )
    return row.idempotency_key


async def test_startup_429_kicks_backoff_pump_and_delivers_once_on_heal(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "startup_429.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    tx = _RateLimitedTransport(rate_limited=True)
    sched = _make_scheduler(store, ledger, tx)
    try:
        tk = "feishu:oc_chat"
        outbox_id = await _seed_pending_outbox(ledger, tk)
        await sched.recover()
        assert tx.attempts >= 1
        assert tx.sent == []
        pump = sched._outbox_retry_task
        assert pump is not None and not pump.done(), (
            "startup recovery must kick _kick_outbox_retry() when rows "
            "remain pending after a failed drain"
        )
        await asyncio.wait_for(tx.retried.wait(), timeout=2.0)
        tx.rate_limited = False
        await asyncio.wait_for(pump, timeout=2.0)
        assert tx.sent == [("oc_chat", "hello boss")]
        row = await ledger.get_outbox_intent(outbox_id)
        assert row is not None and row.status in ("sent", "acked")
        await sched._drain_pending_outbox()
        assert len(tx.sent) == 1
    finally:
        await sched.close()
        await ledger.close()


async def test_startup_successful_drain_does_not_spawn_retry_pump(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "startup_ok.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    tx = _RateLimitedTransport(rate_limited=False)
    sched = _make_scheduler(store, ledger, tx)
    try:
        await _seed_pending_outbox(ledger, "feishu:oc_ok")
        await sched.recover()
        assert tx.sent == [("oc_chat", "hello boss")]
        pump = sched._outbox_retry_task
        assert pump is None or pump.done()
    finally:
        await sched.close()
        await ledger.close()

