"""Issue #72: zero-schema dispatch auto-detach, BFS, and overlap contracts."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections import deque
from pathlib import Path
from typing import Any, cast

import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    FinishReason,
    ModelResponse,
    ToolCall,
)

import nika.runtime.scheduler as scheduler_mod
from nika.contracts import (
    IngressEnvelope,
    PeerMessageRequest,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import RecordedFeishuTransport
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.dispatch_view import (
    format_cross_card_inflight,
)
from nika.runtime.scheduler import NikaScheduler
from nika.storage.ledger_records import ChildTaskSpec, TaskRecord
from tests.support import (
    build_ledger_store,
    load_integration_packs,
    make_scheduler_deps,
    wait_for_condition,
)


def _spec(
    tk: str,
    ev: str,
    kind: TaskKind,
    specialist: str,
    prompt: str,
    *,
    parent: str | None = None,
    call_id: str | None = None,
    async_wait: bool = False,
) -> ChildTaskSpec:
    return ChildTaskSpec(
        parent_task_id=parent if kind == TaskKind.DISPATCH else None,
        origin_event_id=ev,
        origin_call_id=call_id,
        thread_key=tk,
        kind=kind,
        specialist=specialist,
        depth=0,
        prompt=prompt,
        async_wait=async_wait,
    )


def _req(
    message: str,
    *,
    files: tuple[str, ...] = (),
    constraints: str = "",
    wait: bool = True,
) -> PeerMessageRequest:
    return PeerMessageRequest(
        specialist=SpecialistId.CODER,
        message=message,
        files=files,
        constraints=constraints,
        wait=wait,
    )


def _fake_secret() -> str:
    return "ghp_" + "A1b2" * 9


async def _make_parent(
    ledger: Any, tk: str, ev: str = "ev_parent"
) -> TaskRecord:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=ev,
            source="web",
            thread_key=tk,
            prompt="boss",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    await ledger.mark_task_running(dec.task.task_id)
    return cast(TaskRecord, dec.task)


async def test_db_promote_dispatch_async_and_indexed_gate(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "db_prim.db")
    ledger = storage.ledger
    try:
        parent = await _make_parent(ledger, "web:a")
        queued = await ledger.create_card_agent_task(
            _spec(
                "web:a",
                "ev_parent",
                TaskKind.DISPATCH,
                "coder",
                "x" * 300,
                parent=parent.task_id,
                call_id="c_q",
            )
        )
        running = await ledger.create_card_agent_task(
            _spec(
                "web:b",
                "ev_b",
                TaskKind.DISPATCH,
                "coder",
                "y" * 300,
                parent=parent.task_id,
                call_id="c_r",
            )
        )
        await ledger.mark_task_running(running.task_id)
        already = await ledger.create_card_agent_task(
            _spec(
                "web:c",
                "ev_c",
                TaskKind.DISPATCH,
                "coder",
                "z",
                parent=parent.task_id,
                call_id="c_a",
                async_wait=True,
            )
        )
        assert await ledger.promote_dispatch_async(queued.task_id) is True
        assert await ledger.promote_dispatch_async(queued.task_id) is False
        assert await ledger.promote_dispatch_async(running.task_id) is True
        assert await ledger.promote_dispatch_async(running.task_id) is False
        assert await ledger.promote_dispatch_async(already.task_id) is False
        flipped = await ledger.get_task(queued.task_id)
        assert flipped is not None and flipped.async_wait is True

        prompts = await ledger.list_specialist_queue("coder", limit=10)
        assert {t.task_id for t in prompts} == {
            queued.task_id,
            running.task_id,
            already.task_id,
        }

        gate = await ledger.get_dispatch_detach_gate("web:a", "coder")
        assert gate.nd_gate is False
        assert gate.open_detached_sibling is True

        gate_empty = await ledger.get_dispatch_detach_gate("web:none", "eval")
        assert gate_empty.nd_gate is False
        assert gate_empty.open_detached_sibling is False

        with sqlite3.connect(ledger.path) as conn:
            plan_gate = conn.execute(
                "EXPLAIN QUERY PLAN SELECT "
                "EXISTS(SELECT 1 FROM tasks nd "
                "WHERE nd.thread_key = ? AND nd.specialist = ? "
                "AND nd.status = 'need_decision' AND nd.kind != 'consult'), "
                "(EXISTS(SELECT 1 FROM tasks c "
                "WHERE c.thread_key = ? AND c.specialist = ? "
                "AND c.kind = 'dispatch' AND c.kind != 'consult' "
                "AND c.async_wait = 1 AND c.status IN ('queued', 'running') "
                "AND c.reply_delivered_at IS NULL) "
                "OR EXISTS(SELECT 1 FROM tasks c "
                "CROSS JOIN tasks r ON r.parent_task_id = c.task_id "
                "AND r.origin_call_id = 'peer_reply_' || c.task_id "
                "WHERE c.thread_key = ? AND c.specialist = ? "
                "AND c.kind = 'dispatch' AND c.kind != 'consult' "
                "AND c.async_wait = 1 "
                "AND r.status IN ('queued', 'running') "
                "AND r.task_id != ?))",
                (
                    "web:a", "coder", "web:a", "coder",
                    "web:a", "coder", "parent_self",
                ),
            ).fetchall()
            details = " | ".join(str(r[3]) for r in plan_gate)
            assert any(
                idx in details
                for idx in ("tasks_thread_specialist_idx", "tasks_card_agent_latest_idx")
            ), details
            assert "tasks_parent_call_idx" in details
            assert "SCAN tasks" not in details
            plan_prompts = conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM tasks "
                "WHERE specialist = ? AND kind != 'consult' "
                "AND status IN ('running', 'queued') "
                "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, "
                "CASE WHEN origin_event_id LIKE 'decide:%' THEN 0 ELSE 1 END, "
                "CASE WHEN kind = 'ingress' THEN 0 ELSE 1 END, "
                "created_at ASC, rowid ASC LIMIT ?",
                ("coder", 32),
            ).fetchall()
            assert any(
                "tasks_specialist_queue_idx" in str(r[3])
                for r in plan_prompts
            )
    finally:
        await storage.close()


async def test_gate_nd_and_unconsumed_peer_reply_stickiness(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "gate.db")
    ledger = storage.ledger
    try:
        parent = await _make_parent(ledger, "web:nd")
        nd = await ledger.create_card_agent_task(
            _spec(
                "web:nd",
                "ev_parent",
                TaskKind.DISPATCH,
                "coder",
                "need approval",
                parent=parent.task_id,
                call_id="c_nd",
            )
        )
        await ledger.mark_task_running(nd.task_id)
        await ledger.set_task_status(nd.task_id, TaskStatus.NEED_DECISION)
        gate = await ledger.get_dispatch_detach_gate("web:nd", "coder")
        assert gate.nd_gate is True
        assert gate.open_detached_sibling is False
        await ledger.settle_delivered(nd.task_id, "fm_nd", "approved")

        c1 = await ledger.create_card_agent_task(
            _spec(
                "web:nd",
                "ev_parent",
                TaskKind.DISPATCH,
                "coder",
                "async sibling",
                parent=parent.task_id,
                call_id="c_sib",
                async_wait=True,
            )
        )
        await ledger.mark_task_running(c1.task_id)
        await ledger.settle_delivered(c1.task_id, "fm_sib", "done c1")
        await ledger.mark_async_reply_delivered(c1.task_id)
        consumed_gate = await ledger.get_dispatch_detach_gate(
            "web:nd", "coder"
        )
        assert consumed_gate.open_detached_sibling is False

        reply = await ledger.create_card_agent_task(
            _spec(
                "web:nd",
                "ev_parent",
                TaskKind.DISPATCH,
                "main",
                "[异步回包] c1",
                parent=c1.task_id,
                call_id=f"peer_reply_{c1.task_id}",
            )
        )
        unconsumed = await ledger.get_dispatch_detach_gate("web:nd", "coder")
        assert unconsumed.open_detached_sibling is True
        await ledger.mark_task_running(reply.task_id)
        still_open = await ledger.get_dispatch_detach_gate("web:nd", "coder")
        assert still_open.open_detached_sibling is True
        consuming_turn = await ledger.get_dispatch_detach_gate(
            "web:nd", "coder", exclude_task_id=reply.task_id
        )
        assert consuming_turn.open_detached_sibling is False
        await ledger.settle_delivered(reply.task_id, "fm_rep", "consumed")
        closed = await ledger.get_dispatch_detach_gate("web:nd", "coder")
        assert closed.open_detached_sibling is False
    finally:
        await storage.close()


async def test_running_same_session_ahead_detaches_within_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_mod, "_SYNC_DISPATCH_QUEUE_GRACE_S", 0.05)
    storage = build_ledger_store(tmp_path / "foreign.db")
    ledger = storage.ledger
    deps = make_scheduler_deps(storage, object(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def _spy_sync(**kwargs: Any) -> None:
        emitted.append((str(kwargs["state"]), dict(kwargs.get("detail") or {})))

    monkeypatch.setattr(sched, "_emit_state_sync", _spy_sync)
    try:
        blocker = await ledger.create_card_agent_task(
            _spec("web:card_b", "ev_a", TaskKind.INGRESS, "coder", "busy")
        )
        await ledger.mark_task_running(blocker.task_id)
        parent = await _make_parent(ledger, "web:card_b", "ev_b")
        t0 = time.perf_counter()
        res = await sched._execute_peer_message_child(
            parent, _req("只读审计 `src/nika/runtime/scheduler.py`"), call_key="mp_1"
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5, f"blocked {elapsed:.3f}s"
        assert res.content is not None
        assert "async_fallback=true" in res.content
        assert "async_wait=true" in res.content
        child = await ledger.get_latest_card_agent("web:card_b", "coder")
        assert child is not None
        assert child.async_wait is True
        assert child.status == TaskStatus.QUEUED
        assert any(
            st == "queued" and d.get("mode") == "async"
            for st, d in emitted
        )
        assert child.task_id in sched._async_watchers
    finally:
        await sched.close()
        await storage.close()


async def test_nd_gate_detaches_immediately_without_focus_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = build_ledger_store(tmp_path / "nd.db")
    ledger = storage.ledger
    deps = make_scheduler_deps(storage, object(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    restore_calls = 0

    async def _spy_restore(*args: Any, **kwargs: Any) -> None:
        nonlocal restore_calls
        restore_calls += 1

    monkeypatch.setattr(sched, "_restore_focus_after_dispatch", _spy_restore)
    try:
        parent = await _make_parent(ledger, "web:nd_card")
        c1 = await ledger.create_card_agent_task(
            _spec(
                "web:nd_card",
                "ev_parent",
                TaskKind.DISPATCH,
                "coder",
                "need approval",
                parent=parent.task_id,
                call_id="mp_0",
            )
        )
        await ledger.mark_task_running(c1.task_id)
        await ledger.set_task_status(c1.task_id, TaskStatus.NEED_DECISION)
        await ledger.set_focus_specialist("web:nd_card", "coder")
        t0 = time.perf_counter()
        res = await sched._execute_peer_message_child(
            parent, _req("followup"), call_key="mp_1"
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.2
        assert res.content and "approval_gate" in res.content
        assert restore_calls == 0
        c2 = await ledger.get_latest_card_agent("web:nd_card", "coder")
        assert c2 is not None and c2.task_id != c1.task_id
        assert c2.async_wait is True
        assert await ledger.get_focus_specialist("web:nd_card") == "coder"
    finally:
        await sched.close()
        await storage.close()


async def test_unconsumed_peer_reply_keeps_next_dispatch_detached(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "sticky.db")
    ledger = storage.ledger
    deps = make_scheduler_deps(storage, object(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    try:
        parent = await _make_parent(ledger, "web:sticky")
        c1 = await ledger.create_card_agent_task(
            _spec(
                "web:sticky",
                "ev_parent",
                TaskKind.DISPATCH,
                "coder",
                "first async",
                parent=parent.task_id,
                call_id="mp_1",
                async_wait=True,
            )
        )
        await ledger.mark_task_running(c1.task_id)
        await ledger.settle_delivered(c1.task_id, "fm_c1", "done c1")
        wake = await ledger.create_card_agent_task(
            _spec(
                "web:sticky",
                "ev_parent",
                TaskKind.DISPATCH,
                "main",
                "[异步回包] c1",
                parent=c1.task_id,
                call_id=f"peer_reply_{c1.task_id}",
            )
        )
        await ledger.mark_async_reply_delivered(c1.task_id)
        assert wake.status == TaskStatus.QUEUED
        t0 = time.perf_counter()
        res = await sched._execute_peer_message_child(
            parent, _req("second sync request"), call_key="mp_2"
        )
        assert time.perf_counter() - t0 < 0.2
        assert res.content and "detached_sibling" in res.content
        c2 = await ledger.get_latest_card_agent("web:sticky", "coder")
        assert c2 is not None and c2.task_id != c1.task_id
        assert c2.async_wait is True
    finally:
        await sched.close()
        await storage.close()


async def test_foreign_ingress_race_after_creation_still_detaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_mod, "_SYNC_DISPATCH_QUEUE_GRACE_S", 0.05)
    storage = build_ledger_store(tmp_path / "race.db")
    ledger = storage.ledger
    deps = make_scheduler_deps(storage, object(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    orig_ensure = sched._runs.ensure_task

    async def _insert_foreign_ingress() -> None:
        foreign = await ledger.create_card_agent_task(
            _spec("web:foreign", "ev_f", TaskKind.INGRESS, "coder", "直聊插队")
        )
        await ledger.mark_task_running(foreign.task_id)

    def _hold_runner(task: TaskRecord) -> None:
        if task.kind == TaskKind.DISPATCH:
            asyncio.create_task(_insert_foreign_ingress())
            return
        orig_ensure(task)

    monkeypatch.setattr(sched._runs, "ensure_task", _hold_runner)
    try:
        parent = await _make_parent(ledger, "web:race")
        t0 = time.perf_counter()
        res = await sched._execute_peer_message_child(
            parent, _req("sync work"), call_key="mp_race"
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5
        assert res.content and "async_fallback=true" in res.content
        child = await ledger.get_latest_card_agent("web:race", "coder")
        assert child is not None and child.async_wait is True
    finally:
        await sched.close()
        await storage.close()


async def test_already_running_after_grace_stays_synchronous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_mod, "_SYNC_DISPATCH_QUEUE_GRACE_S", 0.02)
    monkeypatch.setattr(
        scheduler_mod, "_SYNC_DISPATCH_TOTAL_BUDGET_S", 0.2, raising=False
    )
    storage = build_ledger_store(tmp_path / "running_sync.db")
    ledger = storage.ledger
    deps = make_scheduler_deps(storage, object(), NikaToolRuntime())
    sched = NikaScheduler(deps)

    async def _hold_turn(*_a: Any, **_k: Any) -> None:
        await asyncio.Future()

    monkeypatch.setattr(sched, "_run_turn", _hold_turn)

    async def _fake_report(store: Any, spec: Any, settled: Any) -> Any:
        return Completed(f"SYNC_DONE:{settled.task_id}")

    monkeypatch.setattr(
        scheduler_mod, "format_child_report_with_receipt", _fake_report
    )
    try:
        parent = await _make_parent(ledger, "web:runsync")

        async def _start_and_finish() -> None:
            await asyncio.sleep(0.005)
            child = await ledger.get_latest_card_agent("web:runsync", "coder")
            assert child is not None
            await ledger.mark_task_running(child.task_id)
            await asyncio.sleep(0.04)
            await ledger.settle_delivered(child.task_id, "fm_1", "ok")
            sched._runs.notify_settled(child.task_id)

        bg = asyncio.create_task(_start_and_finish())
        res = await sched._execute_peer_message_child(
            parent, _req("quick run"), call_key="mp_sync"
        )
        await bg
        assert res.content and res.content.startswith("SYNC_DONE:")
        assert "async_fallback" not in res.content
        child = await ledger.get_latest_card_agent("web:runsync", "coder")
        assert child is not None and child.async_wait is False
    finally:
        await sched.close()
        await storage.close()


class _EndToEndProvider:
    """Scripted main->message_peer(coder) with controllable coder gate."""

    def __init__(self) -> None:
        self.release_a = asyncio.Event()
        self.release_child = asyncio.Event()
        self.main_tool_outputs: list[str] = []
        self.wake_prompts: list[str] = []
        self.wake_finals = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        last_msg = request.messages[-1]
        last = last_msg.content or ""
        is_child = "（分身协作 ·" in last
        if last_msg.role == "user" and "HOLD_A" in last:
            await self.release_a.wait()
            return ModelResponse(
                content="A_DONE", finish_reason=FinishReason.STOP
            )
        if is_child:
            await self.release_child.wait()
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_child",
                        "report_task",
                        json.dumps({"status": "done", "summary": "CHILD_OK"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if last_msg.role == "user" and "[异步回包 | peer_reply_" in last:
            self.wake_prompts.append(last)
            self.wake_finals += 1
            return ModelResponse(content="WAKE_ACK", finish_reason=FinishReason.STOP)
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        if tool_msgs:
            self.main_tool_outputs.extend(tool_msgs)
            return ModelResponse(content="MAIN_DONE", finish_reason=FinishReason.STOP)
        if "DISPATCH_B" in last:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "mp_b",
                        "message_peer",
                        json.dumps(
                            {
                                "specialist": "coder",
                                "message": "只读审计 `src/nika/runtime/scheduler.py`",
                                "wait": True,
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(content="PLAIN_ACK", finish_reason=FinishReason.STOP)


async def test_e2e_autodetach_wake_and_crash_recovery_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_mod, "_SYNC_DISPATCH_QUEUE_GRACE_S", 0.05)
    storage = build_ledger_store(tmp_path / "e2e.db")
    provider = _EndToEndProvider()
    runtime = NikaToolRuntime()
    packs = load_integration_packs(runtime)
    sched1 = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        await sched1.ingest(
            IngressEnvelope(
                event_id="ev_hold_a",
                source="web",
                thread_key="web:card_b",
                prompt="HOLD_A",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )

        async def _a_running() -> bool:
            hold = await storage.ledger.get_latest_card_agent("web:card_b", "coder")
            if hold is None:
                return False
            rows = await storage.ledger.list_session_queue(hold.session_id)
            return any(
                t.status == TaskStatus.RUNNING and t.kind == TaskKind.INGRESS
                for t in rows
            )

        await wait_for_condition(_a_running)
        t0 = time.perf_counter()
        await sched1.ingest(
            IngressEnvelope(
                event_id="ev_b",
                source="web",
                thread_key="web:card_b",
                prompt="DISPATCH_B",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="main",
            )
        )

        async def _b_done() -> bool:
            t = await storage.ledger.get_latest_card_agent("web:card_b", "main")
            return t is not None and t.status == TaskStatus.DONE

        await wait_for_condition(_b_done)
        assert time.perf_counter() - t0 < 3.0
        assert any("async_fallback=true" in s for s in provider.main_tool_outputs)
        child = await storage.ledger.get_latest_card_agent("web:card_b", "coder")
        assert child is not None and child.async_wait is True

        for bg in list(sched1._runs.active_tasks):
            bg.cancel()
        await asyncio.gather(*sched1._runs.active_tasks, return_exceptions=True)
        await sched1.close()

        provider.release_a.set()
        provider.release_child.set()
        sched2 = NikaScheduler(
            SchedulerDeps(
                ledger=storage.ledger,
                store=storage.store,
                provider=provider,
                runtime=runtime,
                packs=packs,
                feishu_transport=RecordedFeishuTransport(),
            )
        )
        try:
            await sched2.recover()
            await asyncio.wait_for(sched2.drain(), timeout=4)

            async def _woken() -> bool:
                return provider.wake_finals >= 1

            await wait_for_condition(_woken)
            await asyncio.wait_for(sched2.drain(), timeout=4)
            assert provider.wake_finals == 1
            assert any("CHILD_OK" in p for p in provider.wake_prompts)
            final_child = await storage.ledger.get_task(child.task_id)
            assert final_child is not None
            assert final_child.status == TaskStatus.DONE
            tasks = await storage.ledger.list_tasks_for_thread("web:card_b")
            wakes = [
                t
                for t in tasks
                if str(t.origin_call_id or "").startswith("peer_reply_")
            ]
            assert len(wakes) == 1
            assert wakes[0].status == TaskStatus.DONE
        finally:
            await sched2.close()
    finally:
        provider.release_a.set()
        provider.release_child.set()
        for bg in list(sched1._runs.active_tasks):
            if not bg.done():
                bg.cancel()
        await asyncio.gather(
            *sched1._runs.active_tasks, return_exceptions=True
        )
        await sched1.close()
        await storage.close()


async def test_same_card_consult_excluded_from_gate_and_overlap(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "same_card.db")
    ledger = storage.ledger
    try:
        parent = await _make_parent(ledger, "web:same")
        c_consult = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_parent",
                origin_call_id="consult_1",
                thread_key="web:same",
                kind=TaskKind.CONSULT,
                specialist="coder",
                depth=1,
                prompt="blind review `src/nika/runtime/scheduler.py`",
                async_wait=True,
            )
        )
        assert c_consult.kind == TaskKind.CONSULT
        gate = await ledger.get_dispatch_detach_gate("web:same", "coder")
        assert gate.nd_gate is False
        assert gate.open_detached_sibling is False
        active = await ledger.list_specialist_queue("coder", limit=10)
        notice = format_cross_card_inflight(
            active, specialist="coder", thread_key="web:other",
        )
        assert notice == ""
    finally:
        await storage.close()


def _bfs_dispatch_model(*, proposed: bool) -> tuple[int, list[str], Any]:
    """Exhaustive BFS over 2 dispatches + foreign ingress + ND + crash.

    State: (main, runner, queue, c1, c2, nd, consumed, recovered, grace_fired)
    INV-01: sync wait behind foreign work must always have a bounded grace
    exit and never remain after grace fires.
    """
    init = ("IDLE", "IDLE", (), "NONE", "NONE", False, (), False, False)
    seen = {init}
    q: deque[tuple[Any, ...]] = deque([init])
    violations: list[str] = []
    foreign_witness = None
    crash_recovered = False

    while q:
        st = q.popleft()
        main, runner, queue, c1, c2, nd, consumed, recovered, grace = st
        foreign_blocking = main == "SYNC_WAIT" and c1 in ("SYNC",) and (
            runner == "FOREIGN"
            or ("C1" in queue and "FOREIGN_Q" in queue[: queue.index("C1")])
        )
        if foreign_blocking:
            if foreign_witness is None and not proposed:
                foreign_witness = st
            if proposed and grace:
                violations.append(f"INV01:{st}")
        if proposed and c2 == "SYNC" and (
            nd or c1 in ("ASYNC", "SETTLED_UNWOKEN", "REPLY_OPEN")
        ):
            violations.append(f"INV05_sticky:{st}")
        if "C2_REPLY" in consumed and c1 in (
            "ASYNC", "SETTLED_UNWOKEN", "REPLY_OPEN"
        ):
            violations.append(f"INV06_order:{st}")
        if consumed.count("C1_REPLY") > 1 or consumed.count("C2_REPLY") > 1:
            violations.append(f"INV07_dup:{st}")

        def push(ns: tuple[Any, ...]) -> None:
            nonlocal crash_recovered
            if ns not in seen:
                if ns[7]:
                    crash_recovered = True
                seen.add(ns)
                q.append(ns)

        sticky = nd or c1 in ("ASYNC", "SETTLED_UNWOKEN", "REPLY_OPEN")
        foreign_busy = runner == "FOREIGN" or "FOREIGN_Q" in queue

        # A. main dispatches C1
        if main == "IDLE" and c1 == "NONE":
            mode = "ASYNC" if (proposed and (sticky or foreign_busy)) else "SYNC"
            nmain = "ASYNC_RET" if mode == "ASYNC" else "SYNC_WAIT"
            push((nmain, runner, (*queue, "C1"), mode, c2, nd, consumed,
                  recovered, False))

        # B. main dispatches C2 after C1 retired async / finished
        c1_retired = c1 in ("ASYNC", "SETTLED_UNWOKEN", "REPLY_OPEN", "CONSUMED")
        if c1_retired and c2 == "NONE":
            mode = "ASYNC" if (proposed and (sticky or foreign_busy)) else "SYNC"
            push((main, runner, (*queue, "C2"), c1, mode, nd, consumed,
                  recovered, grace))

        # C. foreign ingress jumps ahead of queued C1 (before grace fired)
        if "C1" in queue and "FOREIGN_Q" not in queue and not grace:
            idx = queue.index("C1")
            nq = (*queue[:idx], "FOREIGN_Q", *queue[idx:])
            push((main, runner, nq, c1, c2, nd, consumed, recovered, grace))

        # D. grace timer expires while C1 still queued behind foreign work
        if proposed and main == "SYNC_WAIT" and c1 == "SYNC" and not grace:
            if foreign_blocking:
                push(("ASYNC_RET", runner, queue, "ASYNC", c2, nd, consumed,
                      recovered, True))

        # E. ND approval gate rises / clears
        if not nd and c1 == "CONSUMED" and c2 == "NONE":
            push((main, runner, queue, c1, c2, True, consumed, recovered, grace))
        if nd:
            push((main, runner, queue, c1, c2, False, consumed, recovered, grace))

        # F. runner picks next task when not ND-gated
        if runner == "IDLE" and queue and not nd:
            nxt, rest = queue[0], queue[1:]
            if nxt == "FOREIGN_Q":
                push((main, "FOREIGN", rest, c1, c2, nd, consumed, recovered, grace))
            elif nxt == "C1":
                push((main, "C1", rest, c1, c2, nd, consumed, recovered, grace))
            elif nxt == "C2":
                push((main, "C2", rest, c1, c2, nd, consumed, recovered, grace))

        # G. running task settles
        if runner == "FOREIGN":
            push((main, "IDLE", queue, c1, c2, nd, consumed, recovered, grace))
        elif runner == "C1":
            nc1 = "SETTLED_UNWOKEN" if c1 == "ASYNC" else "CONSUMED"
            nmain = "DONE" if main == "SYNC_WAIT" else main
            push((nmain, "IDLE", queue, nc1, c2, nd, consumed, recovered, grace))
        elif runner == "C2":
            nc2 = "DONE" if c2 == "SYNC" else "C2_UNWOKEN"
            push((main, "IDLE", queue, c1, nc2, nd, consumed, recovered, grace))

        # H. materialize & consume C1 wake reply (only when main not SYNC_WAIT)
        if c1 == "SETTLED_UNWOKEN" and main != "SYNC_WAIT":
            push((main, runner, queue, "REPLY_OPEN", c2, nd, consumed,
                  recovered, grace))
        if c1 == "REPLY_OPEN" and main != "SYNC_WAIT":
            push((main, runner, queue, "CONSUMED", c2, nd,
                  (*consumed, "C1_REPLY"), recovered, grace))
        if c2 == "C2_UNWOKEN" and main != "SYNC_WAIT":
            if c1 == "CONSUMED":
                push((main, runner, queue, c1, "DONE", nd,
                      (*consumed, "C2_REPLY"), recovered, grace))

        # I. crash + recover reattaches watcher exactly once
        if not recovered and (
            c1 in ("ASYNC", "SETTLED_UNWOKEN", "REPLY_OPEN") or c2 == "C2_UNWOKEN"
        ):
            nc1 = "CONSUMED" if c1 == "REPLY_OPEN" else c1
            ncons = (*consumed, "C1_REPLY") if c1 == "REPLY_OPEN" else consumed
            nc2 = "DONE" if c2 == "C2_UNWOKEN" else c2
            if c2 == "C2_UNWOKEN" and c1 == "CONSUMED":
                ncons = (*ncons, "C2_REPLY")
            push(("DONE", runner, queue, nc1, nc2, nd, ncons, True, grace))

    return len(seen), violations, (foreign_witness, crash_recovered)


def test_bfs_dispatch_state_machine_zero_violations() -> None:
    n_old, viol_old, (witness, _) = _bfs_dispatch_model(proposed=False)
    assert n_old >= 10
    assert witness is not None, "legacy sync must exhibit foreign-block"
    assert not viol_old
    n_new, viol_new, (witness_new, crash_ok) = _bfs_dispatch_model(
        proposed=True
    )
    assert n_new > 50
    assert witness_new is None
    assert crash_ok is True
    assert viol_new == []


def _mk_task(
    tid: str,
    tk: str,
    kind: TaskKind,
    status: TaskStatus,
    prompt: str,
) -> TaskRecord:
    return TaskRecord(
        task_id=tid,
        session_id=f"s_{tid}",
        parent_task_id=None,
        origin_event_id=f"ev_{tid}",
        origin_call_id=None,
        thread_key=tk,
        kind=kind,
        specialist="coder",
        depth=0,
        status=status,
        report_status=None,
        prompt=prompt,
        reply_target=None,
        summary="",
        final_message_id="",
        created_at="2026-12-12T00:00:00Z",
        updated_at="2026-12-12T00:00:00Z",
    )


async def test_cross_card_queue_excludes_decided_and_orders_fifo(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "queue_order.db")
    ledger = storage.ledger
    try:
        first = await ledger.create_card_agent_task(
            _spec(
                "web:a", "ev_1", TaskKind.DISPATCH, "coder", "normal",
                call_id="c1",
            )
        )
        await ledger.set_task_status(first.task_id, TaskStatus.NEED_DECISION)
        running = await ledger.create_card_agent_task(
            _spec(
                "web:b", "ev_2", TaskKind.DISPATCH, "coder", "running_task",
                call_id="c2",
            )
        )
        await ledger.mark_task_running(running.task_id)
        human = await ledger.create_card_agent_task(
            _spec(
                "web:a", "ev_3", TaskKind.INGRESS, "coder", "human",
            )
        )
        prompts = await ledger.list_specialist_queue("coder", limit=10)
        assert [t.task_id for t in prompts] == [
            running.task_id,
            human.task_id,
        ]
    finally:
        await storage.close()


async def test_r1_running_long_ttft_exceeds_sync_budget_detaches_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running child stuck in long TTFT detaches at total sync budget and
    delivers exactly one async peer_reply, never double-receipting."""
    import time

    monkeypatch.setattr(scheduler_mod, "_SYNC_DISPATCH_QUEUE_GRACE_S", 0.02)
    monkeypatch.setattr(
        scheduler_mod, "_SYNC_DISPATCH_TOTAL_BUDGET_S", 0.08, raising=False
    )
    storage = build_ledger_store(tmp_path / "ttft_budget.db")
    ledger = storage.ledger
    deps = make_scheduler_deps(storage, object(), NikaToolRuntime())
    sched = NikaScheduler(deps)

    async def _hold_turn(*_a: Any, **_k: Any) -> None:
        await asyncio.Future()

    monkeypatch.setattr(sched, "_run_turn", _hold_turn)

    async def _fake_report(store: Any, spec: Any, settled: Any) -> Any:
        return Completed(f"ASYNC_DONE:{settled.task_id}")

    delivered: list[str] = []

    async def _spy_deliver(parent: Any, child: Any, prompt: str) -> None:
        delivered.append(prompt)

    monkeypatch.setattr(
        scheduler_mod, "format_child_report_with_receipt", _fake_report
    )
    monkeypatch.setattr(sched, "_deliver_async_reply", _spy_deliver)
    try:
        parent = await _make_parent(ledger, "web:ttft")

        async def _run_child() -> None:
            await asyncio.sleep(0.005)
            child = await ledger.get_latest_card_agent("web:ttft", "coder")
            assert child is not None
            await ledger.mark_task_running(child.task_id)
            # Simulate long TTFT beyond total sync budget.
            await asyncio.sleep(0.16)
            await ledger.settle_delivered(child.task_id, "fm_1", "ok")
            sched._runs.notify_settled(child.task_id)

        bg = asyncio.create_task(_run_child())
        t0 = time.monotonic()
        res = await sched._execute_peer_message_child(
            parent, _req("long ttft run"), call_key="mp_ttft"
        )
        elapsed = time.monotonic() - t0
        child = await ledger.get_latest_card_agent("web:ttft", "coder")
        assert child is not None
        assert elapsed < 0.14, elapsed
        assert "async_fallback=true" in (res.content or "")
        assert child.async_wait is True
        await bg
        for _ in range(40):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert len(delivered) == 1
        assert "ASYNC_DONE:" in delivered[0]
    finally:
        await sched.close()
        await storage.close()


def test_r2_cross_card_inflight_notice_objective_no_cancel_nudge() -> None:
    """Cross-card notice states objective in-flight counts only; no regex NLP
    intent guessing and no cancel_task_id nudge."""
    from nika.runtime.dispatch_view import format_cross_card_inflight

    secret = _fake_secret()
    active = [
        _mk_task(
            "t_a1", "web:a", TaskKind.INGRESS, TaskStatus.RUNNING,
            f"只读审计 `src/nika/runtime/scheduler.py` token={secret}",
        ),
        _mk_task(
            "t_a2", "web:a", TaskKind.DISPATCH, TaskStatus.QUEUED,
            "edit src/nika/storage/db.py",
        ),
        _mk_task(
            "t_local", "web:b", TaskKind.DISPATCH, TaskStatus.RUNNING,
            "same card task",
        ),
    ]
    notice = format_cross_card_inflight(
        active, specialist="coder", thread_key="web:b"
    )
    assert "1 张卡" in notice
    assert "2 个任务在途" in notice
    assert "文件分工" in notice
    assert secret not in notice
    assert "cancel_task_id" not in notice
    assert "跨卡重复只读审计" not in notice
    assert "跨卡写冲突风险" not in notice
