"""Hard efficiency & edge-case contracts for specialist message queues."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from nextloop import (
    AgentLoop,
    CandidateRequest,
    FinishReason,
    ModelResponse,
    ToolCall,
)

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import RecordedFeishuTransport
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.run_queue import RunQueue
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec, TaskRecord
from tests.support import (
    LocalPocketContractServer,
    build_ledger_store,
    load_integration_packs,
    pocket_http_client,
    register_integration_tools,
    wait_for_condition,
)


def _child_spec(
    tk: str, ev: str, kind: TaskKind, spec: str, prompt: str
) -> ChildTaskSpec:
    return ChildTaskSpec(
        parent_task_id="task_parent" if kind == TaskKind.DISPATCH else None,
        origin_event_id=ev,
        origin_call_id=f"call_{ev}" if kind == TaskKind.DISPATCH else None,
        thread_key=tk,
        kind=kind,
        specialist=spec,
        depth=0,
        prompt=prompt,
    )


async def test_human_ingress_jumps_ahead_of_queued_background_dispatches(
    tmp_path: Path,
) -> None:
    ledger = build_ledger_store(tmp_path / "prio.db").ledger
    try:
        running = await ledger.create_card_agent_task(
            _child_spec("web:a", "a1", TaskKind.DISPATCH, "coder", "bg running")
        )
        bg1 = await ledger.create_card_agent_task(
            _child_spec(
                "web:a", "b1", TaskKind.DISPATCH, "coder", "bg queued 1"
            )
        )
        bg2 = await ledger.create_card_agent_task(
            _child_spec(
                "web:a", "c1", TaskKind.DISPATCH, "coder", "bg queued 2"
            )
        )
        human = await ledger.create_card_agent_task(
            _child_spec("web:a", "u1", TaskKind.INGRESS, "coder", "boss urgent")
        )
        await ledger.mark_task_running(running.task_id)
        queue = await ledger.list_session_queue(running.session_id)
        assert [t.task_id for t in queue] == [
            running.task_id,
            human.task_id,
            bg1.task_id,
            bg2.task_id,
        ]
        await ledger.settle_delivered(running.task_id, "fm_a", "ok")
        nxt = await ledger.get_next_queued_session_task(running.session_id)
        assert nxt is not None and nxt.task_id == human.task_id
    finally:
        await ledger.close()


async def test_cancel_queued_peer_message_skips_execution(
    tmp_path: Path,
) -> None:
    ledger = build_ledger_store(tmp_path / "cancel.db").ledger
    ran: list[str] = []
    release = asyncio.Event()
    started = asyncio.Event()

    async def _run_turn(task: TaskRecord, input_id: str | None) -> None:
        del input_id
        ran.append(task.prompt)
        await ledger.mark_task_running(task.task_id)
        if task.prompt == "blocking":
            started.set()
            await release.wait()
        await ledger.settle_delivered(task.task_id, f"fm_{task.task_id}", "ok")

    try:
        t0 = await ledger.create_card_agent_task(
            _child_spec("web:a", "a0", TaskKind.DISPATCH, "coder", "blocking")
        )
        stale = await ledger.create_card_agent_task(
            _child_spec("web:a", "a1", TaskKind.DISPATCH, "coder", "stale work")
        )
        rq = RunQueue(ledger, AgentLoop(), _run_turn)
        rq.ensure_task(t0)
        await asyncio.wait_for(started.wait(), timeout=2)
        cancelled = await ledger.cancel_queued_task(
            stale.task_id, thread_key="web:a"
        )
        assert cancelled is True
        rq.wake_all()
        release.set()
        await rq.drain()
        assert ran == ["blocking"]
        after = await ledger.get_task(stale.task_id)
        assert after is not None and after.status == TaskStatus.FAILED
    finally:
        await ledger.close()


class _ScriptedMainCoderProvider:
    def __init__(self, *, async_mode: bool = False) -> None:
        self.async_mode = async_mode
        self.coder_started = asyncio.Event()
        self.release_coder = asyncio.Event()
        self.main_tool_results: list[str] = []
        self.main_user_prompts: list[str] = []
        self.main_finals: list[str] = []
        self.coder_calls = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        last = request.messages[-1].content or ""
        if "你是 coder" in sys_p:
            self.coder_calls += 1
            self.coder_started.set()
            await self.release_coder.wait()
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"r_{self.coder_calls}",
                        "report_task",
                        json.dumps(
                            {"status": "done", "summary": "only edited auth.py"}
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        self.main_user_prompts.append(last)
        if "peer_reply_" in last:
            return ModelResponse(
                content="异步结果已交付", finish_reason=FinishReason.STOP
            )
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        if tool_msgs:
            self.main_tool_results.extend(tool_msgs)
            if self.async_mode and len(tool_msgs) == 1:
                return ModelResponse(
                    content="SLA 阈值是 500ms，可达鸭那边排上队了",
                    finish_reason=FinishReason.STOP,
                )
            return ModelResponse(
                content="已交付", finish_reason=FinishReason.STOP
            )
        payload: dict[str, object] = {
            "specialist": "coder",
            "message": "edit auth.py and session.py",
        }
        if self.async_mode:
            payload["wait"] = False
        else:
            payload["wait"] = True
        return ModelResponse(
            tool_calls=(
                ToolCall("mp_1", "message_peer", json.dumps(payload)),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_boss_steer_into_child_is_surfaced_to_main_report(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "steer_vis.db")
    provider = _ScriptedMainCoderProvider()
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
            packs = load_integration_packs(runtime)
            sched = NikaScheduler(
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
                tk = "web:boss_steer"
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_bs_1",
                        source="web",
                        thread_key=tk,
                        prompt="dispatch",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await asyncio.wait_for(provider.coder_started.wait(), timeout=3)
                await sched.apply_control(
                    ControlAction(
                        action=ControlActionKind.SWITCH,
                        thread_key=tk,
                        source="web",
                        target="coder",
                    )
                )
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_bs_2",
                        source="web",
                        thread_key=tk,
                        prompt="别碰 session.py，只改 auth.py",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                provider.release_coder.set()
                await asyncio.wait_for(sched.drain(), timeout=3)
                joined = "\n".join(provider.main_tool_results)
                assert "[user_intervention:" in joined
                assert "别碰 session.py" in joined
            finally:
                await sched.close()
    finally:
        await storage.close()


async def test_async_message_peer_returns_immediately_and_wakes_main_on_settle(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "async_mp.db")
    provider = _ScriptedMainCoderProvider(async_mode=True)
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
            packs = load_integration_packs(runtime)
            sched = NikaScheduler(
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
                tk = "web:async_mp"
                t0 = time.monotonic()
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_am_1",
                        source="web",
                        thread_key=tk,
                        prompt="queue fix and check SLA",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await asyncio.wait_for(provider.coder_started.wait(), timeout=3)
                for _ in range(300):
                    tasks = await storage.ledger.list_tasks_for_thread(tk)
                    main_tasks = [
                        t for t in tasks if t.specialist == SpecialistId.MAIN
                    ]
                    if main_tasks and main_tasks[-1].status == TaskStatus.DONE:
                        break
                    await asyncio.sleep(0.02)
                elapsed = time.monotonic() - t0
                # Main must report back without waiting for coder (~70ms local,
                # the old 60ms poll path took seconds). Bound stays far below
                # the 6s poll budget above; 6.0s still rejects that regression.
                assert elapsed < 6.0, f"main blocked for {elapsed:.2f}s"
                assert main_tasks[-1].status == TaskStatus.DONE
                assert any(
                    "queued" in r or "排队" in r
                    for r in provider.main_tool_results
                )
                provider.release_coder.set()
                for _ in range(150):
                    prompts = "\n".join(provider.main_user_prompts)
                    if "peer_reply_" in prompts or "异步回包" in prompts:
                        break
                    await asyncio.sleep(0.02)
                await asyncio.wait_for(sched.drain(), timeout=3)
                all_prompts = "\n".join(provider.main_user_prompts)
                assert "异步回包" in all_prompts
                assert "only edited auth.py" in all_prompts
            finally:
                await sched.close()
    finally:
        await storage.close()



async def test_cancel_running_child_task_stops_execution(
    tmp_path: Path,
) -> None:
    ledger = build_ledger_store(tmp_path / "cancel_run.db").ledger
    started = asyncio.Event()
    cancel_seen = asyncio.Event()
    ran: list[str] = []

    async def _run_turn(task: TaskRecord, input_id: str | None) -> None:
        del input_id
        await ledger.mark_task_running(task.task_id)
        if task.prompt == "long child":
            started.set()
            await asyncio.wait_for(cancel_seen.wait(), timeout=2)
            return
        ran.append(task.prompt)
        await ledger.settle_delivered(task.task_id, f"fm_{task.task_id}", "ok")

    try:
        child = await ledger.create_card_agent_task(
            _child_spec(
                "web:a", "cr1", TaskKind.DISPATCH, "coder", "long child"
            )
        )
        rq = RunQueue(ledger, AgentLoop(), _run_turn)
        rq.ensure_task(child)
        await asyncio.wait_for(started.wait(), timeout=2)
        rec = await ledger.cancel_dispatch_task(
            child.task_id, thread_key="web:a"
        )
        assert rec is not None and rec.status == TaskStatus.RUNNING
        cancel_seen.set()
        await asyncio.sleep(0.02)
        after = await ledger.get_task(child.task_id)
        assert after is not None and after.status == TaskStatus.FAILED
    finally:
        await ledger.close()



def test_relative_read_falls_back_to_workspace_root(tmp_path: Path) -> None:
    from nika.memory.wiki import WikiMount, _read_target_path

    ws = tmp_path / "ws"
    wiki_work = ws / "wiki_work"
    wiki_personal = ws / "wiki_personal"
    (ws / "src").mkdir(parents=True)
    wiki_work.mkdir()
    wiki_personal.mkdir()
    target = ws / "src" / "app.py"
    target.write_text("X = 1\n", encoding="utf-8")
    mount = WikiMount(wiki_work, wiki_personal)
    resolved = _read_target_path("src/app.py", mount.repo_map(), (ws,))
    assert resolved.read_text(encoding="utf-8") == "X = 1\n"


def test_user_intervention_extracted_from_live_surface_user_message() -> None:
    from nextloop import EventType, NewEvent

    from nika.runtime.team_ops import _extract_user_interventions

    ev = NewEvent(
        event_type=EventType.USER_MESSAGE,
        turn=1,
        step=2,
        payload={
            "message": {
                "role": "user",
                "content": "[来自 牢大（本人插话，优先响应）]\n别改 session.py",
            }
        },
    )
    notes = _extract_user_interventions(
        "original goal", [ev]  # type: ignore[list-item]
    )
    assert notes == ["别改 session.py"]


async def test_steer_arriving_during_turn_setup_is_not_dropped(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "setup_race.db")
    provider = _ScriptedMainCoderProvider()
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    seen_by_coder: list[str] = []
    orig_complete = provider.complete

    async def _spy_complete(
        request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            seen_by_coder.extend(m.content or "" for m in request.messages)
        return await orig_complete(request, attempt=attempt, cancel=cancel)

    provider.complete = _spy_complete  # type: ignore[method-assign]
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
            packs = load_integration_packs(runtime)
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=storage.ledger,
                    store=storage.store,
                    provider=provider,
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            orig_drain = sched._drain_initial_prompt

            async def _slow_drain(task: TaskRecord) -> str:
                prompt = await orig_drain(task)
                if task.specialist == SpecialistId.CODER:
                    await asyncio.sleep(0.2)
                return prompt

            sched._drain_initial_prompt = (  # type: ignore[method-assign]
                _slow_drain
            )
            try:
                tk = "web:setup_race"
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_sr_1",
                        source="web",
                        thread_key=tk,
                        prompt="dispatch",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                for _ in range(100):
                    agent = await storage.ledger.get_latest_card_agent(
                        tk, "coder"
                    )
                    if agent is not None and agent.status == TaskStatus.RUNNING:
                        break
                    await asyncio.sleep(0.01)
                await sched.apply_control(
                    ControlAction(
                        action=ControlActionKind.SWITCH,
                        thread_key=tk,
                        source="web",
                        target="coder",
                    )
                )
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_sr_2",
                        source="web",
                        thread_key=tk,
                        prompt="窗口期插话别丢",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await asyncio.wait_for(provider.coder_started.wait(), timeout=3)
                provider.release_coder.set()
                await asyncio.wait_for(sched.drain(), timeout=3)
                assert any("窗口期插话别丢" in m for m in seen_by_coder)
                assert "[user_intervention:" in "\n".join(
                    provider.main_tool_results
                )
            finally:
                await sched.close()
    finally:
        await storage.close()


class _RollbackProvider:
    def __init__(self) -> None:
        self.edited = asyncio.Event()
        self.old_task_id = ""
        self.seen_config = ""

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        last = request.messages[-1].content or ""
        if "你是 coder" in sys_p:
            return self._coder_reply(last)
        return self._main_reply(last, request.messages[-1].role)

    def _main_reply(self, last: str, role: str) -> ModelResponse:
        if "start old" in last and role != "tool":
            payload = {
                "specialist": "coder",
                "message": "old task",
                "wait": False,
            }
            return ModelResponse(
                tool_calls=(
                    ToolCall("mp_old", "message_peer", json.dumps(payload)),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if "redo" in last and role != "tool":
            payload = {
                "specialist": "coder",
                "message": "new task",
                "cancel_task_id": self.old_task_id,
                "wait": True,
            }
            return ModelResponse(
                tool_calls=(
                    ToolCall("mp_new", "message_peer", json.dumps(payload)),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(content="ok", finish_reason=FinishReason.STOP)

    def _coder_reply(self, last: str) -> ModelResponse:
        if "old task" in last:
            edits = (
                ToolCall(
                    "e1",
                    "edit",
                    json.dumps(
                        {
                            "path": "config.py",
                            "old_text": "TIMEOUT = 10",
                            "new_text": "TIMEOUT = 60",
                        }
                    ),
                ),
                ToolCall(
                    "w1",
                    "write",
                    json.dumps({"path": "stale.txt", "content": "stale"}),
                ),
            )
            return ModelResponse(
                tool_calls=edits, finish_reason=FinishReason.TOOL_CALLS
            )
        if "stale.txt" in last:
            self.edited.set()
            return ModelResponse(
                tool_calls=(
                    ToolCall("b1", "bash", json.dumps({"command": "sleep 30"})),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if "new task" in last:
            return ModelResponse(
                tool_calls=(
                    ToolCall("r1", "read", json.dumps({"path": "config.py"})),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if "TIMEOUT" in last and "Edited" not in last:
            self.seen_config = last
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "e2",
                        "edit",
                        json.dumps(
                            {
                                "path": "config.py",
                                "old_text": "TIMEOUT = 10",
                                "new_text": "TIMEOUT = 30",
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "rep",
                    "report_task",
                    json.dumps({"status": "done", "summary": "set to 30"}),
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_superseded_running_task_restores_files_before_next_task(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "rollback.db")
    provider = _RollbackProvider()
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    cfg = ws / "config.py"
    cfg.write_text("TIMEOUT = 10\n", encoding="utf-8")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path,
                runtime,
                storage.store,
                storage.ledger,
                client=client,
                isolated_mounts=True,
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=storage.ledger,
                    store=storage.store,
                    provider=provider,
                    runtime=runtime,
                    packs=load_integration_packs(runtime),
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            try:
                tk = "web:rollback"
                await storage.ledger.ensure_thread(tk, source="web")
                await storage.ledger.set_thread_workspace(tk, str(ws))
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_rb_1",
                        source="web",
                        thread_key=tk,
                        prompt="start old",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await asyncio.wait_for(provider.edited.wait(), timeout=3)
                old = await storage.ledger.get_latest_card_agent(tk, "coder")
                assert old is not None
                provider.old_task_id = old.task_id
                assert "60" in cfg.read_text(encoding="utf-8")
                assert (ws / "stale.txt").is_file()

                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_rb_2",
                        source="web",
                        thread_key=tk,
                        prompt="redo",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                        requested_specialist="main",
                    )
                )
                await asyncio.wait_for(sched.drain(), timeout=8)
                assert "TIMEOUT = 10" in provider.seen_config
                assert "60" not in provider.seen_config
                assert not (ws / "stale.txt").exists()
                assert cfg.read_text(encoding="utf-8") == "TIMEOUT = 30\n"
            finally:
                await sched.close()
    finally:
        await storage.close()


def test_file_write_journal_skips_external_edits_and_noop(
    tmp_path: Path,
) -> None:
    from nika.core.write_journal import FileWriteJournal

    journal = FileWriteJournal()
    target = tmp_path / "a.py"
    target.write_text("v0\n", encoding="utf-8")
    journal.capture_before("t1", target)
    target.write_text("v1\n", encoding="utf-8")
    journal.record_after("t1", target)
    journal.discard("t1")
    assert journal.rollback("t1").restored == ()
    assert target.read_text(encoding="utf-8") == "v1\n"

    journal.capture_before("t2", target)
    target.write_text("v2\n", encoding="utf-8")
    journal.record_after("t2", target)
    target.write_text("external\n", encoding="utf-8")
    res = journal.rollback("t2")
    assert res.restored == ()
    assert len(res.conflicts) == 1
    assert target.read_text(encoding="utf-8") == "external\n"


async def test_ledger_hot_paths_use_composite_indexes_and_returning(
    tmp_path: Path,
) -> None:
    from nika.storage.db import _LATEST_CARD_AGENT_SQL

    ledger = build_ledger_store(tmp_path / "idx.db").ledger
    try:
        for i in range(20):
            await ledger.create_card_agent_task(
                _child_spec(
                    "web:c", f"e{i}", TaskKind.DISPATCH,
                    "main" if i % 2 else "coder", "seed",
                )
            )
        ledger._conn.execute("ANALYZE")
        plan_latest = [
            str(r[3])
            for r in ledger._conn.execute(
                "EXPLAIN QUERY PLAN " + _LATEST_CARD_AGENT_SQL,
                ("web:c", "coder"),
            )
        ]
        assert any(
            "tasks_card_agent_latest_idx" in p for p in plan_latest
        ), plan_latest

        plan_prev = [
            str(r[3])
            for r in ledger._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM tasks WHERE session_id = ? "
                "AND task_id != ? AND kind != 'consult' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                ("s1", "t1"),
            )
        ]
        assert any(
            "tasks_session_nonconsult_idx" in p for p in plan_prev
        ), plan_prev

        statements: list[str] = []
        ledger._conn.set_trace_callback(statements.append)
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_idx_1",
                source="web",
                thread_key="web:idx",
                prompt="hot path",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.settle_delivered(dec.task.task_id, "fm_idx_1", "ok")
        ledger._conn.set_trace_callback(None)
        rereads = [
            s
            for s in statements
            if s.startswith("SELECT * FROM tasks WHERE task_id =")
        ]
        assert len(rereads) <= 1, statements
    finally:
        await ledger.close()


async def test_ledger_wal_fast_reader_skips_thread_hop_and_sees_writes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from collections.abc import Callable

    ledger = NikaLedger(tmp_path / "fast_read.db")
    submits: list[int] = []
    orig_submit = ledger._submit

    async def _counting(fn: Callable[[], Any]) -> Any:
        submits.append(1)
        return await orig_submit(fn)

    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_fr_1",
                source="web",
                thread_key="web:fr",
                prompt="fast read",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        assert dec.task is not None
        monkeypatch.setattr(ledger, "_submit", _counting)
        got = await ledger.get_task(dec.task.task_id)
        thread = await ledger.get_thread("web:fr")
        queue = await ledger.list_specialist_queue("coder")
        latest = await ledger.get_latest_card_agent("web:fr", "coder")
        assert got is not None and got.prompt == "fast read"
        assert thread is not None and thread.thread_key == "web:fr"
        assert [t.task_id for t in queue] == [dec.task.task_id]
        assert latest is not None and latest.task_id == dec.task.task_id
        assert len(submits) == 0, f"hot reads offloaded {len(submits)} times"
    finally:
        await ledger.close()


async def test_ledger_concurrent_ingress_and_settle_serialize_cleanly(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "conc.db")
    try:
        async def _one(i: int) -> None:
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"ev_cc_{i}",
                    source="web",
                    thread_key=f"web:cc_{i % 5}",
                    prompt=f"q{i}",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            if dec.task.status == TaskStatus.QUEUED:
                await ledger.mark_task_running(dec.task.task_id)
                await ledger.settle_delivered(
                    dec.task.task_id, f"fm_{i}", "ok"
                )

        await asyncio.gather(*(_one(i) for i in range(60)))
        open_tasks = await ledger.list_unfinished_tasks()
        assert open_tasks == ()
    finally:
        await ledger.close()


async def test_ledger_close_is_exception_safe_and_idempotent(
    tmp_path: Path,
) -> None:
    import sqlite3

    import pytest

    ledger = NikaLedger(tmp_path / "close_safe.db")
    await ledger.ensure_thread("web:cs", source="web")
    await ledger.set_thread_title("web:cs", "warm worker")
    await ledger.get_thread("web:cs")

    def _boom_chmod(*_a: object, **_k: object) -> None:
        raise OSError("chmod denied")

    orig_chmod = Path.chmod
    Path.chmod = _boom_chmod  # type: ignore[method-assign]
    try:
        await asyncio.gather(ledger.close(), ledger.close())
    finally:
        Path.chmod = orig_chmod  # type: ignore[method-assign]
    assert ledger._read_conns == []
    with pytest.raises(RuntimeError, match="NikaLedger is closed"):
        await ledger.get_task("t1")
    with pytest.raises(sqlite3.ProgrammingError):
        ledger._conn.execute("SELECT 1")


async def test_envelope_and_team_queue_use_single_snapshot_reads(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from collections.abc import Callable

    from nika.runtime.message_context import (
        describe_sender,
        load_session_queue,
    )
    from nika.runtime.team_ops import _handle_queue

    ledger = NikaLedger(tmp_path / "snap.db")
    try:
        await ledger.ensure_thread("web:card_x", source="web")
        await ledger.set_thread_title("web:card_x", "发版热修")
        main_task = await ledger.create_card_agent_task(
            _child_spec(
                "web:card_x", "mx1", TaskKind.INGRESS, "main", "boss"
            )
        )
        running = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=main_task.task_id,
                origin_event_id="mx1",
                origin_call_id="call_run",
                thread_key="web:card_x",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="running work " + "x" * 5000,
            )
        )
        await ledger.mark_task_running(running.task_id)
        queued_agent = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=main_task.task_id,
                origin_event_id="mx1",
                origin_call_id="call_q",
                thread_key="web:card_x",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="queued peer work",
            )
        )
        boss = await ledger.create_card_agent_task(
            _child_spec(
                "web:card_x", "ux1", TaskKind.INGRESS, "coder", "urgent"
            )
        )
        await ledger.settle_delivered(boss.task_id, "fm_u", "ok")
        await ledger.settle_delivered(queued_agent.task_id, "fm_q", "ok")
        active = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=main_task.task_id,
                origin_event_id="mx1",
                origin_call_id="call_cur",
                thread_key="web:card_x",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="current",
            )
        )
        thread = await ledger.get_thread("web:card_x")

        parent = await ledger.get_task(active.parent_task_id or "")
        q_tasks = await ledger.list_session_queue(active.session_id, limit=5)
        parents = await ledger.get_tasks_by_ids(
            [t.parent_task_id or "" for t in q_tasks]
        )
        threads = await ledger.get_threads_by_keys(
            [t.thread_key for t in q_tasks]
        )
        expected_lines = [
            "[MessageContext]",
            f"from: {describe_sender(active, parent, thread)}",
        ]
        waiting = [t for t in q_tasks if t.task_id != active.task_id]
        for idx, item in enumerate(waiting, start=2):
            sender = describe_sender(
                item,
                parents.get(item.parent_task_id or ""),
                threads.get(item.thread_key),
            )
            expected_lines.append(f"- #{idx} [等待中] {sender}")

        reads: list[int] = []
        orig_fast = ledger._read_fast

        async def _counting_fast(fn: Callable[[Any], Any]) -> Any:
            reads.append(1)
            return await orig_fast(fn)

        monkeypatch.setattr(ledger, "_read_fast", _counting_fast)
        from nika.runtime.message_context import build_turn_envelope

        env = await build_turn_envelope(ledger, active, thread)
        env_reads = len(reads)
        reads.clear()
        team_out = await _handle_queue(ledger)
        team_reads = len(reads)
        monkeypatch.setattr(ledger, "_read_fast", orig_fast)

        assert env_reads == 1, f"envelope did {env_reads} reads"
        assert team_reads == 1, f"team queue did {team_reads} reads"
        for line in expected_lines:
            assert line in env
        assert "发版热修" in env and "x" * 200 not in env
        assert "发版热修" in team_out.content
        queue_view = await load_session_queue(ledger, active.session_id, limit=5)
        assert queue_view[0].task.task_id == running.task_id
    finally:
        await ledger.close()


async def test_team_queue_snapshot_defers_payload_fetch_and_strips_ws(
    tmp_path: Path,
) -> None:
    from nika.runtime.message_context import load_session_queue
    from nika.runtime.team_ops import _TEAM_SPECIALISTS, _handle_queue
    from nika.storage.ledger_records import task_prompt_preview

    ledger = NikaLedger(tmp_path / "topn.db")
    try:
        await ledger.ensure_thread("web:topn", source="web")
        ws_prompt = " \t\n" * 90 + "ws-heavy tail after whitespace"
        await ledger.create_card_agent_task(
            _child_spec(
                "web:topn", "ws1", TaskKind.INGRESS, "coder", ws_prompt
            )
        )
        big_prompt = "payload " + "y" * 8000
        for spec in _TEAM_SPECIALISTS:
            for i in range(250):
                await ledger.create_card_agent_task(
                    _child_spec(
                        f"web:topn_{spec}",
                        f"{spec}_{i}",
                        TaskKind.DISPATCH,
                        spec,
                        big_prompt,
                    )
                )
        resident = await ledger.get_latest_card_agent("web:topn", "coder")
        assert resident is not None
        expected = task_prompt_preview(resident, limit=42)
        view = await load_session_queue(ledger, resident.session_id, limit=6)
        assert expected and view[0].preview == expected

        samples_ms: list[float] = []
        for _ in range(20):
            t0 = time.perf_counter()
            out = await _handle_queue(ledger)
            samples_ms.append((time.perf_counter() - t0) * 1000)
        median_ms = sorted(samples_ms)[len(samples_ms) // 2]
        assert "coder 消息队列" in out.content
        # Median (not mean) so a single CI pause among the 20 samples cannot
        # trip it; local median ~= 1ms, a per-queue full-table scan is 10x+.
        assert median_ms < 5.0, f"team queue took {median_ms:.2f}ms {samples_ms}"
    finally:
        await ledger.close()


async def test_startup_window_steer_ingest_returns_without_50ms_poll(
    tmp_path: Path, monkeypatch: Any
) -> None:
    storage = build_ledger_store(tmp_path / "fast_steer.db")
    provider = _ScriptedMainCoderProvider()
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    seen_by_coder: list[str] = []
    orig_complete = provider.complete

    async def _spy(
        request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        if "你是 coder" in (request.messages[0].content or ""):
            seen_by_coder.extend(
                m.content or "" for m in request.messages
            )
        return await orig_complete(request, attempt=attempt, cancel=cancel)

    provider.complete = _spy  # type: ignore[method-assign]
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=storage.ledger,
                    store=storage.store,
                    provider=provider,
                    runtime=runtime,
                    packs=load_integration_packs(runtime),
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            orig_drain = sched._drain_initial_prompt
            activation_waits: list[int] = []
            orig_wait = sched._await_loop_activation_steer
            coder_in_drain = asyncio.Event()
            release_drain = asyncio.Event()
            long_sleeps: list[float] = []
            tracking_sleep = False
            real_sleep = asyncio.sleep

            async def _slow_drain(task: TaskRecord) -> str:
                body = await orig_drain(task)
                if task.specialist == SpecialistId.CODER:
                    # Hold coder in the RUNNING-but-not-yet-active window
                    # deterministically instead of racing a wall-clock sleep.
                    coder_in_drain.set()
                    await release_drain.wait()
                return body

            async def _count_wait(
                task: TaskRecord, tagged: str, event_id: str
            ) -> bool:
                activation_waits.append(1)
                return await orig_wait(task, tagged, event_id)

            async def _spy_sleep(
                delay: float = 0, *args: object, **kwargs: object
            ) -> None:
                if tracking_sleep and delay >= 0.05:
                    long_sleeps.append(delay)
                await real_sleep(
                    delay, *args, **kwargs
                )

            monkeypatch.setattr(sched, "_drain_initial_prompt", _slow_drain)
            monkeypatch.setattr(
                sched, "_await_loop_activation_steer", _count_wait
            )
            monkeypatch.setattr(asyncio, "sleep", _spy_sleep)
            try:
                tk = "web:fast_steer"
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_fs_1",
                        source="web",
                        thread_key=tk,
                        prompt="dispatch",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await sched.apply_control(
                    ControlAction(
                        action=ControlActionKind.SWITCH,
                        thread_key=tk,
                        source="web",
                        target="coder",
                    )
                )
                await asyncio.wait_for(coder_in_drain.wait(), timeout=2.0)
                tracking_sleep = True
                t0 = time.perf_counter()
                asyncio.get_running_loop().call_later(
                    0.01, release_drain.set
                )
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_fs_2",
                        source="web",
                        thread_key=tk,
                        prompt="别碰 session.py",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                tracking_sleep = False
                release_drain.set()
                elapsed_ms = (time.perf_counter() - t0) * 1000
                assert len(activation_waits) == 1
                assert long_sleeps == []
                # Steer returns after the 10ms activation window (~13ms local).
                # The structural asserts below (no extra turn, one activation
                # wait, no >=50ms sleeps) are the real regression guards; this
                # bound only catches a fallback turn, which costs seconds.
                assert elapsed_ms < 1000.0, f"steer took {elapsed_ms:.2f}ms"
                tasks_now = await storage.ledger.list_tasks_for_thread(tk)
                followups = [
                    t for t in tasks_now if t.origin_event_id == "ev_fs_2"
                ]
                assert len(followups) == 0, "steer fell back to extra turn"
                provider.release_coder.set()
                await asyncio.wait_for(sched.drain(), timeout=3)
                assert any("别碰 session.py" in m for m in seen_by_coder)
            finally:
                await sched.close()
    finally:
        await storage.close()


async def test_post_drain_unsteerable_message_requeues_without_orphan(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "orphan.db")
    ledger = storage.ledger
    ran: list[str] = []
    release = asyncio.Event()

    async def _run_turn(task: TaskRecord, input_id: str | None) -> None:
        del input_id
        await ledger.mark_task_running(task.task_id)
        if task.prompt.startswith("slow turn"):
            await release.wait()
        ran.append(task.prompt)
        await ledger.settle_delivered(task.task_id, f"fm_{task.task_id}", "ok")

    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=storage.store,
            provider=_ScriptedMainCoderProvider(),
            runtime=NikaToolRuntime(),
            packs=load_integration_packs(NikaToolRuntime()),
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    sched._runs = RunQueue(ledger, AgentLoop(), _run_turn)
    try:
        first = await ledger.create_card_agent_task(
            _child_spec(
                "web:orphan", "ev_or_1", TaskKind.INGRESS,
                "coder", "slow turn first",
            )
        )
        sched._runs.ensure_task(first)
        for _ in range(200):
            cur = await ledger.get_task(first.task_id)
            if cur is not None and cur.status == TaskStatus.RUNNING:
                break
            await asyncio.sleep(0)
        sched._runs.pop_steers(first.task_id)
        t0 = time.perf_counter()
        await sched._steer_active_ingress(
            IngressEnvelope(
                event_id="ev_or_2",
                source="web",
                thread_key="web:orphan",
                prompt="must queue as new turn",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            ),
            first,
        )
        assert time.perf_counter() - t0 < 0.2
        assert sched._runs._pending_steers == {}
        release.set()
        await asyncio.wait_for(sched.drain(), timeout=2)
        assert ran == ["slow turn first", "must queue as new turn"]
        assert await ledger.list_unfinished_tasks() == ()
    finally:
        release.set()
        await sched.close()
        await storage.close()


async def test_concurrent_cards_dispatch_steer_supersede_stress(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "stress.db")
    provider = _ScriptedMainCoderProvider(async_mode=True)
    provider.release_coder.set()
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=storage.ledger,
                    store=storage.store,
                    provider=provider,
                    runtime=runtime,
                    packs=load_integration_packs(runtime),
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            try:
                async def _card(i: int) -> None:
                    tk = f"web:stress_{i}"
                    await sched.ingest(
                        IngressEnvelope(
                            event_id=f"ev_st_{i}_1",
                            source="web",
                            thread_key=tk,
                            prompt="dispatch",
                            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                        )
                    )
                    child = await storage.ledger.get_latest_card_agent(
                        tk, "coder"
                    )
                    if child is not None:
                        await sched._cancel_peer_task(tk, child.task_id)
                    await sched.ingest(
                        IngressEnvelope(
                            event_id=f"ev_st_{i}_2",
                            source="web",
                            thread_key=tk,
                            prompt="followup",
                            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                            requested_specialist="main",
                        )
                    )

                await asyncio.gather(*(_card(i) for i in range(30)))
                # 30 concurrent cards: keep the bound generous so a loaded CI
                # runner does not trip the guard.
                await asyncio.wait_for(sched.drain(), timeout=30)
                assert await storage.ledger.list_unfinished_tasks() == ()
                assert sched._runs._pending_steers == {}
            finally:
                await sched.close()
    finally:
        await storage.close()


def test_workspace_grep_prunes_heavy_dirs_and_stops_at_60_hits(
    tmp_path: Path,
) -> None:
    import re

    from nika.workspace import workspace as w

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text(
        "".join(f"needle_{i}\n" for i in range(80)), encoding="utf-8"
    )
    (repo / "src" / "b.py").write_text("needle_b\n", encoding="utf-8")
    for heavy in ("node_modules", ".venv", "__pycache__", "dist"):
        d = repo / heavy / "sub"
        d.mkdir(parents=True)
        (d / "decoy.py").write_text("needle_decoy\n", encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\x00\x01needle_bin")

    opened: list[str] = []
    orig_single = w._grep_single_file

    def _spy_single(
        file_path: Path,
        rx: re.Pattern[str],
        max_hits: int = 60,
        *,
        context: int = 0,
    ) -> list[Any]:
        opened.append(file_path.name)
        return orig_single(file_path, rx, max_hits, context=context)

    w._grep_single_file = _spy_single
    try:
        res = w._run_grep_sync(repo, "needle_", limit=60)
    finally:
        w._grep_single_file = orig_single
    hit_lines = [ln for ln in res.content.splitlines() if ":L" in ln]
    assert len(hit_lines) == 60
    assert "next_offset=60" in res.content
    assert opened == ["blob.bin", "a.py"], f"kept scanning: {opened}"
    assert "decoy" not in res.content and "bin" not in res.content

    explicit = w._run_grep_sync(repo / "node_modules", "needle_decoy")
    assert "needle_decoy" in explicit.content

    big = tmp_path / "big"
    for heavy in (".venv", "node_modules"):
        for i in range(1500):
            fp = big / heavy / f"pkg{i}"
            fp.mkdir(parents=True)
            (fp / "f.py").write_text("x = 1\n", encoding="utf-8")
    (big / "app.py").write_text("needle_app\n", encoding="utf-8")
    samples_ms: list[float] = []
    for _ in range(10):
        t0 = time.perf_counter()
        assert "needle_app" in w._run_grep_sync(big, "needle_app").content
        samples_ms.append((time.perf_counter() - t0) * 1000)
    median_ms = sorted(samples_ms)[len(samples_ms) // 2]
    # Median of 10 runs: local ~= 0.2ms; walking .venv/node_modules would be
    # 100x+ (1500 pkgs each), so 5ms still catches that regression class.
    assert median_ms < 5.0, f"grep on 3000-file tree took {median_ms:.2f}ms"


def test_workspace_grep_skips_unreadable_dirs_and_matches_crlf_anchors(
    tmp_path: Path,
) -> None:
    import os

    from nika.workspace import workspace as w

    root = tmp_path / "crlf"
    (root / "build").mkdir(parents=True)
    (root / "build" / "doc.md").write_text("# keep in wiki walk\n")
    (root / "a.py").write_bytes(b"alpha\r\nbeta_needle\r\n")
    locked = root / "z_locked"
    locked.mkdir()
    (locked / "secret.py").write_text("needle_secret\n")

    assert any(
        p.name == "doc.md" for p in w.walk_safe_files(root, suffix=".md")
    )
    res = w._run_grep_sync(root, "beta_needle$")
    assert "a.py:L2: beta_needle" in res.content

    if os.geteuid() != 0:
        locked.chmod(0)
        try:
            safe = w._run_grep_sync(root, "alpha")
            assert "a.py:L1: alpha" in safe.content
        finally:
            locked.chmod(0o700)


async def test_drained_tombstone_survives_execute_completion(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "tomb.db")
    ledger = storage.ledger

    async def _run_turn(task: TaskRecord, input_id: str | None) -> None:
        del input_id
        await ledger.mark_task_running(task.task_id)
        rq.pop_steers(task.task_id)
        await ledger.settle_delivered(task.task_id, f"fm_{task.task_id}", "ok")

    rq = RunQueue(ledger, AgentLoop(), _run_turn)
    try:
        t = await ledger.create_card_agent_task(
            _child_spec("web:tomb", "e1", TaskKind.INGRESS, "coder", "work")
        )
        await rq._execute(t, "e1")
        assert await ledger.get_task(t.task_id) is not None
        assert not rq.buffer_steer(t.task_id, input_id="s2", text="late")
        assert rq._pending_steers == {}
    finally:
        await rq.close()
        await storage.close()


async def test_real_wish_turn_requeues_followup_and_binds_active_task(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "wish_requeue.db")
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    wish_started = asyncio.Event()
    release_wish = asyncio.Event()

    class _BlockingWishProvider(_ScriptedMainCoderProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            sys_p = request.messages[0].content or ""
            if "你是 `wish`" in sys_p:
                wish_started.set()
                await release_wish.wait()
                return ModelResponse(
                    content="放大任务书：100 个风险项",
                    finish_reason=FinishReason.STOP,
                )
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    provider = _BlockingWishProvider()
    provider.release_coder.set()

    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=storage.ledger,
                    store=storage.store,
                    provider=provider,
                    runtime=runtime,
                    packs=load_integration_packs(runtime),
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            try:
                tk = "web:wish_rq"
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_wr_1",
                        source="web",
                        thread_key=tk,
                        prompt="/wish 写一篇架构文档",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await asyncio.wait_for(wish_started.wait(), timeout=2)
                out = await sched.ingest_with_outcome(
                    IngressEnvelope(
                        event_id="ev_wr_2",
                        source="web",
                        thread_key=tk,
                        prompt="补充：加上风险章节",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                assert not out.steered and out.task_id
                thread = await storage.ledger.get_thread(tk)
                assert thread is not None
                assert thread.active_task_id == out.task_id
                assert sched._runs._pending_steers == {}
                release_wish.set()
                await asyncio.wait_for(sched.drain(), timeout=5)
                after = await storage.ledger.get_thread(tk)
                assert after is not None and after.active_task_id is None
                assert await storage.ledger.list_unfinished_tasks() == ()
            finally:
                release_wish.set()
                await sched.close()
    finally:
        await storage.close()


def _long_step_drafts(t: int, s: int) -> list[Any]:
    from nextloop import EventType, NewEvent, SurfaceOp

    cid = f"c_{t}_{s}"
    tool = "edit" if s == 2 else "bash"
    args = (
        {"path": f"src/m_{t}.py", "old_text": "a", "new_text": "b"}
        if tool == "edit"
        else {"command": f"echo {s}"}
    )
    bad = t == 40 and s == 12
    return [
        NewEvent(EventType.STEP_START, t, s),
        NewEvent(
            EventType.TOOL_CALL,
            t,
            s,
            surface_op=SurfaceOp.APPEND,
            payload={
                "call_id": cid,
                "name": tool,
                "arguments": json.dumps(args),
            },
        ),
        NewEvent(
            EventType.TOOL_RESULT,
            t,
            s,
            surface_op=SurfaceOp.APPEND,
            payload={
                "call_id": cid,
                "outcome": {
                    "kind": "completed",
                    "content": "rc=1" if bad else "ok " * 500,
                    "is_error": bad,
                },
            },
        ),
    ]


def _long_turn_drafts(t: int, steer: str) -> list[Any]:
    from nextloop import EventType, NewEvent, SurfaceOp

    drafts: list[Any] = [
        NewEvent(EventType.TURN_START, t, 0),
        NewEvent(
            EventType.USER_MESSAGE,
            t,
            0,
            surface_op=SurfaceOp.APPEND,
            payload={"message": {"role": "user", "content": steer}},
        ),
    ]
    for s in range(1, 13):
        drafts.extend(_long_step_drafts(t, s))
    if t == 40:
        drafts.append(
            NewEvent(
                EventType.USER_MESSAGE,
                t,
                3,
                surface_op=SurfaceOp.APPEND,
                payload={"message": {"role": "user", "content": steer}},
            )
        )
    drafts.append(NewEvent(EventType.TURN_END, t, 13))
    return drafts


async def test_long_session_telemetry_projects_only_target_turn_slice(
    tmp_path: Path,
) -> None:
    from nika.runtime.message_context import USER_STEER_PREFIX
    from nika.runtime.team_ops import (
        _extract_user_interventions,
        _group_turns_with_tools,
        extract_turn_telemetry,
        format_child_report_with_receipt,
        format_execution_receipt,
    )

    store = build_ledger_store(tmp_path / "long_sess.db").store
    sid = "sess_long_perf"
    epoch, seq, _ = await store.attach_writer(sid, force=True)
    drafts = []
    for t in range(1, 41):
        steer = f"{USER_STEER_PREFIX}\n旧插话" if t == 3 else f"task {t}"
        if t == 40:
            steer = f"{USER_STEER_PREFIX}\n最新插话只改 A"
        drafts.extend(_long_turn_drafts(t, steer))
    await store.append(sid, epoch, seq + 1, drafts)
    events = list(await store.load_surface(sid))
    try:
        expected_latest = format_execution_receipt(
            extract_turn_telemetry(events, turn=40)
        )
        assert "steps=12" in expected_latest
        assert "bash_nonzero" in expected_latest or "rc=1" in expected_latest
        assert "m_40.py" in expected_latest and "m_39.py" not in expected_latest
        assert _extract_user_interventions("task 40", events) == [
            "最新插话只改 A"
        ]

        settled = TaskRecord(
            task_id="t_perf_40",
            session_id=sid,
            parent_task_id=None,
            origin_event_id="ev_40",
            origin_call_id=None,
            thread_key="web:perf",
            kind=TaskKind.DISPATCH,
            specialist="coder",
            depth=0,
            status=TaskStatus.DONE,
            report_status=None,
            prompt="task 40",
            reply_target=None,
            summary="ok",
            final_message_id="fm_40",
            created_at="2026-12-10T00:00:00Z",
            updated_at="2026-12-10T00:00:00Z",
        )
        samples_ms: list[float] = []
        for _ in range(30):
            t0 = time.perf_counter()
            rep = await format_child_report_with_receipt(
                store, SpecialistId.CODER, settled
            )
            samples_ms.append((time.perf_counter() - t0) * 1000)
        median_ms = sorted(samples_ms)[len(samples_ms) // 2]
        assert expected_latest in rep.content
        assert "最新插话只改 A" in rep.content
        # Median over 30 runs (local ~= 5ms); a re-read of the whole session
        # per turn is 10x+ so the 25ms bound keeps its teeth.
        assert median_ms < 25.0, f"report took {median_ms:.2f}ms"

        group_runs: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            grouped = _group_turns_with_tools(events)
            group_runs.append((time.perf_counter() - t0) * 1000)
        assert len(grouped) == 40
        assert grouped[-1][4] == expected_latest
        # Pure function, ~14ms local: best-of-3 keeps the 100ms bound while
        # ignoring a single scheduler hiccup.
        assert min(group_runs) < 100.0, group_runs
    finally:
        await store.close()


async def test_recovery_resumes_detached_async_child_and_wakes_main(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "crash_async.db")
    provider = _ScriptedMainCoderProvider(async_mode=True)
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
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
            blocker = await storage.ledger.create_card_agent_task(
                _child_spec(
                    "web:crash_async", "blk1", TaskKind.INGRESS, "coder", "hold"
                )
            )
            await storage.ledger.mark_task_running(blocker.task_id)
            tk = "web:crash_async"
            await sched1.ingest(
                IngressEnvelope(
                    event_id="ev_ca_1",
                    source="web",
                    thread_key=tk,
                    prompt="queue fix and check SLA",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            async def _main_done() -> bool:
                t = await storage.ledger.get_latest_card_agent(tk, "main")
                return t is not None and t.status == TaskStatus.DONE

            await wait_for_condition(_main_done)
            main_task = await storage.ledger.get_latest_card_agent(tk, "main")
            assert main_task is not None and main_task.status == TaskStatus.DONE
            child = await storage.ledger.get_latest_card_agent(tk, "coder")
            assert child is not None and child.status == TaskStatus.QUEUED
            for bg in sched1._runs.active_tasks:
                bg.cancel()
            await asyncio.gather(
                *sched1._runs.active_tasks, return_exceptions=True
            )
            await sched1.close()

            provider.release_coder.set()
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
                await asyncio.wait_for(sched2.drain(), timeout=3)
                final_child = await storage.ledger.get_task(child.task_id)
                assert final_child is not None
                assert final_child.status == TaskStatus.DONE
                tasks = await storage.ledger.list_tasks_for_thread(tk)
                wakes = [
                    t for t in tasks
                    if str(t.origin_call_id or "").startswith("peer_reply_")
                ]
                assert wakes, f"missing peer_reply wake: {tasks}"
                assert wakes[0].status == TaskStatus.DONE
            finally:
                await sched2.close()
    finally:
        await storage.close()


async def test_recovery_never_resurrects_superseded_failed_tasks(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "crash_stale.db")
    ledger = storage.ledger
    try:
        parent = await ledger.create_card_agent_task(
            _child_spec("web:cs", "p1", TaskKind.INGRESS, "main", "boss")
        )
        await ledger.mark_task_running(parent.task_id)
        stale = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="p1",
                origin_call_id="call_stale",
                thread_key="web:cs",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="stale work",
            )
        )
        await ledger.cancel_dispatch_task(stale.task_id, thread_key="web:cs")
        sched = NikaScheduler(
            SchedulerDeps(
                ledger=ledger,
                store=storage.store,
                provider=_ScriptedMainCoderProvider(),
                runtime=NikaToolRuntime(),
                packs=load_integration_packs(NikaToolRuntime()),
                feishu_transport=RecordedFeishuTransport(),
            )
        )
        try:
            await sched.recover()
            after = await ledger.get_task(stale.task_id)
            assert after is not None and after.status == TaskStatus.FAILED
        finally:
            await sched.close()
    finally:
        await storage.close()


async def test_recovery_backfills_missing_peer_reply_for_settled_async_child(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "backfill.db")
    ledger = storage.ledger
    provider = _ScriptedMainCoderProvider()
    provider.release_coder.set()
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
            tk = "web:backfill"
            parent = await ledger.create_card_agent_task(
                _child_spec(tk, "bp1", TaskKind.INGRESS, "main", "async boss")
            )
            await ledger.mark_task_running(parent.task_id)
            await ledger.settle_delivered(parent.task_id, "fm_bp1", "queued")
            child = await ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=parent.task_id,
                    origin_event_id="bp1",
                    origin_call_id="call_async",
                    thread_key=tk,
                    kind=TaskKind.DISPATCH,
                    specialist="coder",
                    depth=0,
                    prompt="async work",
                    async_wait=True,
                )
            )
            await ledger.mark_task_running(child.task_id)
            await ledger.settle_delivered(child.task_id, "fm_c1", "child ok")
            # Simulate crash BEFORE peer_reply_ row was ever inserted.
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=storage.store,
                    provider=provider,
                    runtime=runtime,
                    packs=load_integration_packs(runtime),
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            try:
                await sched.recover()
                await asyncio.wait_for(sched.drain(), timeout=3)
                wakes = [
                    t for t in await ledger.list_tasks_for_thread(tk)
                    if str(t.origin_call_id or "").startswith("peer_reply_")
                ]
                assert len(wakes) == 1 and wakes[0].status == TaskStatus.DONE
                summary2 = await sched.recover()
                await asyncio.wait_for(sched.drain(), timeout=3)
                wakes2 = [
                    t for t in await ledger.list_tasks_for_thread(tk)
                    if str(t.origin_call_id or "").startswith("peer_reply_")
                ]
                assert len(wakes2) == 1
                assert summary2.resumed_queued == 0
            finally:
                await sched.close()
    finally:
        await storage.close()


async def test_offline_recovery_and_interrupted_async_child_never_wake_main(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "offline.db")
    ledger = storage.ledger
    try:
        tk = "web:offline"
        parent = await ledger.create_card_agent_task(
            _child_spec(tk, "op1", TaskKind.INGRESS, "main", "async boss")
        )
        await ledger.mark_task_running(parent.task_id)
        await ledger.settle_delivered(parent.task_id, "fm_op1", "queued")
        child = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="op1",
                origin_call_id="call_off",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="mid-tool work",
                async_wait=True,
            )
        )
        await ledger.mark_task_running(child.task_id)
        sched = NikaScheduler(
            SchedulerDeps(
                ledger=ledger,
                store=storage.store,
                provider=_ScriptedMainCoderProvider(),
                runtime=NikaToolRuntime(),
                packs=load_integration_packs(NikaToolRuntime()),
                feishu_transport=RecordedFeishuTransport(),
            )
        )
        try:
            await sched.recover_offline()
            after = await ledger.get_task(child.task_id)
            assert after is not None and after.status == TaskStatus.INTERRUPTED
            wakes = [
                t for t in await ledger.list_tasks_for_thread(tk)
                if str(t.origin_call_id or "").startswith("peer_reply_")
            ]
            assert wakes == []
        finally:
            await sched.close()
    finally:
        await storage.close()


async def _recover_and_count_wakes(
    storage: Any,
    runtime: NikaToolRuntime,
    provider: _ScriptedMainCoderProvider,
    tk: str,
) -> tuple[int, int]:
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=load_integration_packs(runtime),
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        await sched.recover()
        await asyncio.wait_for(sched.drain(), timeout=3)
        wakes = [
            t
            for t in await storage.ledger.list_tasks_for_thread(tk)
            if str(t.origin_call_id or "").startswith("peer_reply_")
        ]
        pending = await storage.ledger.list_unwoken_detached_children()
        return len(wakes), len(pending)
    finally:
        await sched.close()


async def test_recovery_never_backfills_synchronous_message_peer(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "sync_no_backfill.db")
    provider = _ScriptedMainCoderProvider()
    provider.release_coder.set()
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    tk = "web:sync_no_backfill"
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path, runtime, storage.store, storage.ledger, client=client
            )
            sched1 = NikaScheduler(
                SchedulerDeps(
                    ledger=storage.ledger,
                    store=storage.store,
                    provider=provider,
                    runtime=runtime,
                    packs=load_integration_packs(runtime),
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            try:
                await sched1.ingest(
                    IngressEnvelope(
                        event_id="ev_sync_nb",
                        source="web",
                        thread_key=tk,
                        prompt="sync edit please",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await asyncio.wait_for(sched1.drain(), timeout=3)
            finally:
                await sched1.close()
            before = len(provider.main_user_prompts)
            assert provider.main_tool_results
            wakes, pending = await _recover_and_count_wakes(
                storage, runtime, provider, tk
            )
            assert (wakes, pending) == (0, 0)
            assert len(provider.main_user_prompts) == before
    finally:
        await storage.close()


async def test_recovery_never_rewakes_steered_async_child(
    tmp_path: Path, monkeypatch: Any
) -> None:
    storage = build_ledger_store(tmp_path / "steered_no_backfill.db")
    ledger = storage.ledger
    provider = _ScriptedMainCoderProvider(async_mode=True)
    provider.release_coder.set()
    runtime = NikaToolRuntime()
    tk = "web:steered_nb"
    try:
        parent = await ledger.create_card_agent_task(
            _child_spec(tk, "sp1", TaskKind.INGRESS, "main", "boss")
        )
        await ledger.mark_task_running(parent.task_id)
        child = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="sp1",
                origin_call_id="call_steered",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="async work",
                async_wait=True,
            )
        )
        await ledger.mark_task_running(child.task_id)
        await ledger.settle_delivered(child.task_id, "fm_sc1", "done")
        sched1 = NikaScheduler(
            SchedulerDeps(
                ledger=ledger,
                store=storage.store,
                provider=provider,
                runtime=runtime,
                packs=load_integration_packs(runtime),
                feishu_transport=RecordedFeishuTransport(),
            )
        )
        try:
            monkeypatch.setattr(
                sched1._loop, "steer", AsyncMock(return_value=True)
            )
            await sched1._deliver_async_reply(parent, child, "reply")
            updated = await ledger.get_task(child.task_id)
            assert updated is not None and updated.reply_delivered_at
        finally:
            await sched1.close()
        await ledger.settle_delivered(parent.task_id, "fm_sp1", "boss ok")
        wakes, pending = await _recover_and_count_wakes(
            storage, runtime, provider, tk
        )
        assert (wakes, pending) == (0, 0)
    finally:
        await storage.close()


async def test_preview_bridge_preserves_delta_events_and_slices_latest_turn(
    tmp_path: Path,
) -> None:
    from nextloop import (
        EventType,
        NewEvent,
        PreviewEvent,
        PreviewKind,
        SurfaceOp,
    )

    from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge

    storage = build_ledger_store(tmp_path / "bridge_coalesce.db")
    store = storage.store
    sid = "sess_bridge_perf"
    epoch, seq, _ = await store.attach_writer(sid, force=True)
    drafts = []
    for turn in (1, 2):
        drafts.append(NewEvent(EventType.TURN_START, turn, 0))
        count = 25 if turn == 1 else 1
        for s in range(1, count + 1):
            cid = f"c_{turn}_{s}"
            drafts.append(NewEvent(EventType.STEP_START, turn, s))
            drafts.append(
                NewEvent(
                    EventType.TOOL_CALL,
                    turn,
                    s,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": cid,
                        "name": "bash",
                        "arguments": json.dumps(
                            {"command": f"echo {turn}-{s}"}
                        ),
                    },
                )
            )
            drafts.append(
                NewEvent(
                    EventType.TOOL_RESULT,
                    turn,
                    s,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": cid,
                        "outcome": {"kind": "completed", "content": "ok"},
                    },
                )
            )
        drafts.append(NewEvent(EventType.TURN_END, turn, count))
    await store.append(sid, epoch, seq + 1, drafts)
    bus = OutputEventBus(storage.ledger)
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key="web:bridge_perf",
        task_id="task_bp",
        session_id=sid,
        specialist="coder",
        store=store,
    )
    try:
        for tok in ("alpha ", "beta ", "gamma"):
            bridge.publish(
                PreviewEvent(
                    "st", 1, sid, 2, 1, 1, PreviewKind.DELTA,
                    {"channel": "content", "delta": tok},
                )
            )
        bridge.publish(
            PreviewEvent("st", 2, sid, 2, 1, 2, PreviewKind.ATTEMPT_STARTED)
        )
        bridge.publish(
            PreviewEvent(
                "st", 3, sid, 2, 1, 2, PreviewKind.DELTA,
                {"channel": "content", "delta": "retry"},
            )
        )
        bridge.publish(
            PreviewEvent("st", 4, sid, 2, 2, 1, PreviewKind.ATTEMPT_STARTED)
        )
        await bridge.flush()
        events = await bus.replay("web:bridge_perf", limit=200)
        deltas = [
            e.payload["delta"] for e in events if e.kind == "text_delta"
        ]
        assert deltas == ["alpha ", "beta ", "gamma", "retry"]
        tool_steps = [
            e.payload["tools"]
            for e in events
            if e.kind == "step" and e.payload.get("tools")
        ]
        assert len(tool_steps) == 1
        summary = str(tool_steps[0][0]["args_summary"])
        assert "echo 2-1" in summary
    finally:
        await storage.close()


async def test_preview_bridge_flush_waits_for_inflight_tool_projection(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from collections.abc import Sequence

    from nextloop import (
        Event,
        EventType,
        NewEvent,
        PreviewEvent,
        PreviewKind,
        SurfaceOp,
    )

    from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge

    storage = build_ledger_store(tmp_path / "bridge_flush_race.db")
    store = storage.store
    sid = "sess_flush_race"
    epoch, seq, _ = await store.attach_writer(sid, force=True)
    await store.append(
        sid,
        epoch,
        seq + 1,
        [
            NewEvent(EventType.TURN_START, 1, 0),
            NewEvent(EventType.STEP_START, 1, 1),
            NewEvent(
                EventType.TOOL_CALL,
                1,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "c1",
                    "name": "bash",
                    "arguments": json.dumps({"command": "echo settled"}),
                },
            ),
            NewEvent(
                EventType.TOOL_RESULT,
                1,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": "c1",
                    "outcome": {"kind": "completed", "content": "ok"},
                },
            ),
        ],
    )
    orig_load = store.load_surface
    entered, release = asyncio.Event(), asyncio.Event()
    loads: list[int] = []

    async def _gated_load(session_id: str) -> Sequence[Event]:
        loads.append(1)
        entered.set()
        await release.wait()
        return await orig_load(session_id)

    monkeypatch.setattr(store, "load_surface", _gated_load)
    bus = OutputEventBus(storage.ledger)
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key="web:flush_race",
        task_id="task_fr",
        session_id=sid,
        specialist="coder",
        store=store,
    )
    try:
        bridge.publish(
            PreviewEvent("st", 1, sid, 1, 2, 1, PreviewKind.ATTEMPT_STARTED)
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        flush_task = asyncio.create_task(bridge.flush())
        await asyncio.sleep(0.02)
        assert not flush_task.done(), "flush returned before tools drained"
        release.set()
        await asyncio.wait_for(flush_task, timeout=2)
        await bus.emit(
            thread_key="web:flush_race",
            task_id="task_fr",
            session_id=sid,
            specialist="coder",
            kind="final",
            payload={"text": "FINAL REPLY"},
        )
        await asyncio.sleep(0.02)
        events = await bus.replay("web:flush_race", limit=100)
        kinds = [
            (e.kind, bool(e.payload.get("tools"))) for e in events
        ]
        assert ("step", True) in kinds
        assert kinds.index(("step", True)) < kinds.index(("final", False))
        assert len(loads) <= 2
    finally:
        await storage.close()
