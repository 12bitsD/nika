"""Scheduler Delivery regression scenarios consolidated from Rounds 1-10."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import stat
from collections.abc import (
    AsyncIterator,
    Callable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    EventStore,
    EventType,
    FinalMessage,
    FinishReason,
    LoopConfig,
    ModelProvider,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
    ToolConfig,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
    TurnOutcome,
    TurnStatus,
)

from nika.config import WikiRepoConfig
from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    IngressSource,
    OutputEvent,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.attachments import AttachmentStore
from nika.core.tools import NikaToolRuntime, OutermostToolRuntime
from nika.daemon.export import _export_async
from nika.im.feishu import (
    FeishuAdapter,
    FeishuInboundEvent,
    LiveStatusCardSession,
    PreviewProgressBridge,
    RecordedFeishuTransport,
)
from nika.im.feishu_live import FeishuStateSyncListener
from nika.im.lark_tools import CliResult, register_lark_cli_tools
from nika.im.pocket import (
    PocketCallbackNotice,
)
from nika.memory.wiki_registry import WikiRegistry
from nika.runtime.delivery import TaskDeliveryOwner
from nika.runtime.events import OutputEventBus
from nika.runtime.orchestration import (
    CONSULT_FORBIDDEN_TOOLS,
    _require_consult_args,
)
from nika.runtime.scheduler import NikaScheduler, SchedulerDeps
from nika.skills.packs import SpecialistPack
from nika.skills.trace_tools import purge_eligible_threads
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import (
    SCHEMA_VERSION,
    ChildTaskSpec,
    TaskRecord,
)
from tests.support import (
    LocalPocketContractServer,
    build_ledger_store,
    load_integration_packs,
    pocket_http_client,
    register_integration_tools,
)
from tests.support import SchedulerStack as _round10b_Stack
from tests.support import integration_stack as _stage4_stack
from tests.support import scheduler_stack as _round10b_stack


@dataclass
class _stage3_Harness:
    ledger: NikaLedger
    sched: NikaScheduler
    feishu: FeishuAdapter
    tx: RecordedFeishuTransport


@asynccontextmanager
async def _stage3_harness(
    tmp_path: Path, provider: ModelProvider
) -> AsyncIterator[_stage3_Harness]:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    ledger = storage.ledger
    store = storage.store
    try:
        tx = RecordedFeishuTransport()
        runtime = NikaToolRuntime()
        srv = LocalPocketContractServer(agent_token="tok")
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path,
                runtime,
                store,
                ledger,
                client=client,
                isolated_mounts=True,
            )
            packs = load_integration_packs(runtime)
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=store,
                    provider=provider,
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=tx,
                )
            )
            feishu = FeishuAdapter(
                scheduler=sched, allowlist=frozenset({"ou_owner"})
            )
            try:
                yield _stage3_Harness(
                    ledger=ledger, sched=sched, feishu=feishu, tx=tx
                )
            finally:
                await sched.close()
    finally:
        await storage.close()


class _stage3_SuccessfulProvider:
    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(content="ok", finish_reason=FinishReason.STOP)


def _stage3_coder_consult_step(request: CandidateRequest) -> ModelResponse:
    tool_msgs = [m.content or "" for m in request.messages if m.role == "tool"]
    if not tool_msgs:
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "nested_bad",
                    "consult_peer",
                    '{"specialist":"eval","artifact":"x","question":"y"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )
    assert any("depth >= 1" in tm for tm in tool_msgs)
    return ModelResponse(
        content="BLIND_VERDICT: drop AbstractFactory, use plain dict.",
        finish_reason=FinishReason.STOP,
    )


class _stage3_ConsultAndDepthProvider:
    def __init__(self) -> None:
        self.consult_messages: list[tuple[str, ...]] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_prompt = request.messages[0].content or ""
        if "你是 coder" in sys_prompt:
            self.consult_messages.append(
                tuple(m.content or "" for m in request.messages[1:])
            )
            return _stage3_coder_consult_step(request)
        if not any(m.role == "tool" for m in request.messages):
            args_json = '{"specialist":"coder","artifact":"class AbstractFactory: pass","question":"too complex?"}'
            return ModelResponse(
                tool_calls=(ToolCall("cp_1", "consult_peer", args_json),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(
            content="Adopted peer verdict: use plain dict.",
            finish_reason=FinishReason.STOP,
        )


def _stage3_coder_self_consult_step(
    tool_msgs: list[str],
) -> tuple[ModelResponse, str]:
    if not tool_msgs:
        args_json = '{"specialist":"coder","artifact":"x","question":"y"}'
        return (
            ModelResponse(
                tool_calls=(ToolCall("self_cp", "consult_peer", args_json),),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            "",
        )
    return (
        ModelResponse(
            tool_calls=(
                ToolCall(
                    "r_done",
                    "report_task",
                    '{"status":"done","summary":"checked"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        ),
        tool_msgs[-1],
    )


class _stage3_ConsultIsolationAndSelfBlockProvider:
    def __init__(self) -> None:
        self.consult_tool_names: tuple[str, ...] = ()
        self.self_consult_err: str = ""

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        user_p = request.messages[-1].content or ""
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        if "你是 coder" in sys_p and "[Peer Review Question]" in user_p:
            self.consult_tool_names = tuple(t.name for t in request.tools)
            return ModelResponse(
                content="read-only peer ok", finish_reason=FinishReason.STOP
            )
        if "你是 coder" in sys_p:
            resp, err = _stage3_coder_self_consult_step(tool_msgs)
            if err:
                self.self_consult_err = err
            return resp
        if "self_test" in user_p:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "d_self",
                        "message_peer",
                        '{"specialist":"coder","message":"try self consult"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if not tool_msgs:
            args_json = (
                '{"specialist":"coder","artifact":"a=1","question":"ok?"}'
            )
            return ModelResponse(
                tool_calls=(ToolCall("cp_ro", "consult_peer", args_json),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)


async def _stage3_noop_tool(
    args: Mapping[str, Any], ctx: ToolContext
) -> Completed:
    return Completed("ok")


async def test_drain_surfaces_background_runner_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _stage3_harness(tmp_path, _stage3_SuccessfulProvider()) as h:

        async def _crash_loop_run(ctx: Any) -> Any:
            del ctx
            raise RuntimeError("runner exploded")

        monkeypatch.setattr(h.sched._loop, "run", _crash_loop_run)
        await h.feishu.handle_event(
            FeishuInboundEvent(
                "om_crash",
                "ou_owner",
                "oc_crash",
                thread_id="omt_crash",
                text="trigger runner crash",
            )
        )
        with pytest.raises(RuntimeError, match="runner exploded"):
            await h.sched.drain()
        tasks = await h.ledger.list_tasks_for_thread("feishu:thread:omt_crash")
        assert len(tasks) == 1
        assert tasks[0].status == TaskStatus.FAILED


async def test_all_five_specialist_packs_load_and_enforce_scopes(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    async with pocket_http_client(srv) as client:
        register_integration_tools(
            tmp_path,
            runtime,
            storage.store,
            storage.ledger,
            client=client,
            isolated_mounts=True,
        )
        packs = load_integration_packs(runtime)
        assert set(packs.keys()) == {
            SpecialistId.MAIN,
            SpecialistId.TOP_TALENT,
            SpecialistId.CODER,
            SpecialistId.DOC_RESEARCH,
            SpecialistId.EVAL,
            "wish",
        }
        for specialist in (
            SpecialistId.MAIN,
            SpecialistId.TOP_TALENT,
            SpecialistId.CODER,
            SpecialistId.DOC_RESEARCH,
            SpecialistId.EVAL,
        ):
            assert "bash" in packs[specialist].tools
        assert "write" not in packs[SpecialistId.EVAL].tools
        assert "wiki" in packs[SpecialistId.TOP_TALENT].tools
        runtime.bind_session(
            SessionIdentity(
                session_id="s_tt_wiki",
                task_id="t_tt_wiki",
                specialist=SpecialistId.TOP_TALENT,
                kind=TaskKind.INGRESS,
            )
        )
        denied = await runtime.invoke_direct(
            "wiki",
            {
                "action": "upsert",
                "repo": "work",
                "path": "a.md",
                "content": "x",
            },
            session_id="s_tt_wiki",
        )
        assert denied.is_error is True
    await storage.close()


async def test_consult_peer_clean_context_and_depth1_hard_cap(
    tmp_path: Path,
) -> None:
    provider = _stage3_ConsultAndDepthProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        await h.feishu.handle_event(
            FeishuInboundEvent(
                "om_secret_chat",
                "ou_owner",
                "oc_c",
                thread_id="omt_c",
                text="PRIVATE_CHAT_TOKEN_991: review my design",
            )
        )
        await h.sched.drain()
        assert len(provider.consult_messages) == 2
        peer_seen = "\n".join(provider.consult_messages[0])
        assert "AbstractFactory" in peer_seen
        assert all(
            "PRIVATE_CHAT_TOKEN_991" not in "\n".join(m)
            for m in provider.consult_messages
        )
        tasks = await h.ledger.list_tasks_for_thread("feishu:thread:omt_c")
        consults = [t for t in tasks if t.kind == TaskKind.CONSULT]
        assert len(consults) == 1 and consults[0].depth == 1


async def test_stage3_blind_review_regressions(tmp_path: Path) -> None:
    provider = _stage3_ConsultIsolationAndSelfBlockProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        await h.feishu.handle_event(
            FeishuInboundEvent(
                "om_ro", "ou_owner", "oc_r", thread_id="omt_r1", text="ro_check"
            )
        )
        await h.sched.drain()
        assert "write" not in provider.consult_tool_names
        assert "edit" not in provider.consult_tool_names
        assert "bash" not in provider.consult_tool_names
        assert "read" in provider.consult_tool_names
        await h.feishu.handle_event(
            FeishuInboundEvent(
                "om_sc",
                "ou_owner",
                "oc_r",
                thread_id="omt_r2",
                text="self_test",
            )
        )
        await h.sched.drain()
        assert "itself" in provider.self_consult_err


async def test_atomic_handoff_child_and_null_origin_cap(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "nika.storage.db")
    try:
        root = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id="synthetic_root",
                origin_event_id=None,
                origin_call_id="c0",
                thread_key="feishu:thread:omt_atomic",
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=0,
                prompt="alarm task",
                reply_target=None,
            )
        )
        await ledger.record_report(
            root.task_id, ReportStatus.HANDOFF, "reroute to main"
        )
        await ledger.settle_delivered(root.task_id, "fm_ho", "reroute to main")
        active = await ledger.get_active_task("feishu:thread:omt_atomic")
        ho_child = await ledger.get_handoff_child(root.task_id)
        assert active is not None and ho_child is not None
        assert active.task_id == ho_child.task_id
        assert ho_child.specialist == SpecialistId.MAIN
        assert ho_child.status == TaskStatus.QUEUED
        assert ho_child.origin_event_id == "synthetic_root"
        assert await ledger.count_handoffs(ho_child.origin_event_id) == 1
    finally:
        await ledger.close()


async def test_consult_excludes_v2_mutations_and_accepts_string_pack_keys(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "consult-v2.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    for name in ("read", *CONSULT_FORBIDDEN_TOOLS):
        runtime.register(
            ToolSpec(
                name=name,
                description=name,
                parameters={"type": "object", "properties": {}},
                mode=ToolExecutionMode.PARALLEL,
                effect=ToolEffect.READ_ONLY,
            ),
            _stage3_noop_tool,
        )
    pack = SpecialistPack(
        specialist=SpecialistId.CODER,
        loop_config=LoopConfig(system_prompt="coder"),
        tools=frozenset(("read", *CONSULT_FORBIDDEN_TOOLS)),
        skills=(),
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_stage3_ConsultIsolationAndSelfBlockProvider(),
            runtime=runtime,
            packs={SpecialistId.CODER: pack},
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        task = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id="parent_v2",
                origin_event_id="parent_v2",
                origin_call_id="review_v2",
                thread_key="web:consult_v2",
                kind=TaskKind.CONSULT,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="review only",
            )
        )
        scoped, _ = sched._assemble_runtime_and_config(task, pack)
        visible = {spec.name for spec in scoped.catalog()}
        assert "read" in visible
        assert visible.isdisjoint(CONSULT_FORBIDDEN_TOOLS)
        assert {
            "git_host_push",
            "lark_full",
            "wiki_propose_or_write",
            "schedule_ctl",
        }.issubset(CONSULT_FORBIDDEN_TOOLS)
        ident = SessionIdentity(
            session_id="sess_string_keys",
            task_id="task_string_keys",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
        )
        _, target, prompt = _require_consult_args(
            ident,
            {"specialist": "coder", "artifact": "code", "question": "safe?"},
            {"coder": pack},
        )
        assert target == SpecialistId.CODER
        assert "code" in prompt and "safe?" in prompt
    finally:
        try:
            await sched.close()
        finally:
            store.close()
            await ledger.close()


async def _stage4_seed_running_task(
    ledger: NikaLedger,
    store: EventStore,
    event_id: str,
    events: list[NewEvent],
) -> str:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=event_id,
            source=IngressSource.FEISHU,
            thread_key=f"feishu:dm:{event_id}",
            prompt=f"prompt {event_id}",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, f"oc_{event_id}"),
        )
    )
    assert dec.task is not None
    await ledger.set_task_status(dec.task.task_id, TaskStatus.RUNNING)
    epoch, seq, _ = await store.attach_writer(dec.task.session_id, force=True)
    await store.append(dec.task.session_id, epoch, seq + 1, events)
    return dec.task.task_id


async def _stage4_seed_crash_states(
    ledger: NikaLedger, store: EventStore
) -> tuple[str, str, str]:
    pend_id = await _stage4_seed_running_task(
        ledger,
        store,
        "ev_pend",
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "e1"}),
            NewEvent(
                EventType.FINAL_MESSAGE,
                1,
                1,
                payload={
                    "final_message_id": "fm_crash_1",
                    "content": "RECOVERED_FINAL_OK",
                },
            ),
        ],
    )
    mid_id = await _stage4_seed_running_task(
        ledger,
        store,
        "ev_mid",
        [NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "e2"})],
    )
    d_q = await ledger.accept_ingress(
        IngressEnvelope(
            event_id="ev_queued",
            source=IngressSource.FEISHU,
            thread_key="feishu:dm:oc_q",
            prompt="queued before crash",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_q"),
        )
    )
    assert d_q.task is not None
    return (pend_id, mid_id, d_q.task.task_id)


async def test_crash_recovery_redelivers_unwedges_and_resumes_queued(
    tmp_path: Path,
) -> None:
    async with _stage4_stack(tmp_path) as st:
        pend_id, mid_id, q_id = await _stage4_seed_crash_states(
            st.ledger, st.store
        )
        report = await st.sched.recover()
        await st.sched.drain()
        assert (
            report.redelivered,
            report.failed_interrupted,
            report.resumed_queued,
        ) == (1, 1, 1)
        t_pend = await st.ledger.get_task(pend_id)
        t_mid = await st.ledger.get_task(mid_id)
        t_q = await st.ledger.get_task(q_id)
        assert t_pend is not None and t_pend.status == TaskStatus.DONE
        assert t_mid is not None and t_mid.status == TaskStatus.INTERRUPTED
        assert await st.ledger.get_active_task("feishu:dm:ev_mid") is None
        assert t_q is not None and t_q.status == TaskStatus.DONE
        assert any("RECOVERED_FINAL_OK" in t for t in st.tx.final_card_texts)
        assert any(
            "ACK:queued before crash" in t for t in st.tx.final_card_texts
        )


class _round10b_FailingCardTransport(RecordedFeishuTransport):
    async def send_card(self, channel_id: str, text: str) -> str:
        del channel_id, text
        raise RuntimeError("send unavailable")

    async def patch_card(self, card_id: str, text: str) -> None:
        del card_id, text
        raise RuntimeError("patch unavailable")


async def _round10b_ingress(
    ledger: NikaLedger,
    *,
    event_id: str = "feishu:om_task",
    thread_key: str = "feishu:dm:oc_task",
    reply_target: ReplyTarget | None = None,
) -> TaskRecord:
    decision = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=event_id,
            source="pocket"
            if thread_key.startswith("pocket:")
            else "feishu_dm",
            thread_key=thread_key,
            prompt="perform the requested operation",
            reply_target=reply_target
            or ReplyTarget(ReplyKind.FEISHU_CARD, "oc_task"),
        )
    )
    assert decision.task is not None
    return decision.task


async def _round10b_assert_real_denial_grants_exact_scope(
    st: _round10b_Stack,
    task: TaskRecord,
    denial: str,
    scope: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await st.ledger.record_report(
        task.task_id, ReportStatus.NEED_DECISION, denial
    )
    await st.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
    monkeypatch.setattr(st.sched, "_spawn_runner", lambda *args: None)
    result = await st.sched.apply_control(
        ControlAction(
            action=ControlActionKind.DECIDE,
            thread_key=task.thread_key,
            source="web",
            decision="approve",
            approval_id=task.task_id,
        )
    )
    assert result["ok"] is True
    assert st.runtime._approvals.get(task.session_id) == {scope: 1}
    resumed = await st.ledger.get_task(task.task_id)
    assert resumed is not None and resumed.pending_approval_scope == ""
    await st.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
    repaused = await st.ledger.get_task(task.task_id)
    assert repaused is not None and repaused.pending_approval_scope == ""
    assert st.runtime.consume_approval(task.session_id, scope)
    assert not st.runtime.consume_approval(task.session_id, scope)


def _round10b_real_wiki_denial(
    root: Path,
    rel_path: str,
    default_write_dir: str,
    existing_content: str = "",
) -> str:
    root.mkdir(parents=True, exist_ok=True)
    if existing_content:
        (root / rel_path).write_text(existing_content, encoding="utf-8")
    registry = WikiRegistry(
        {
            "personal": WikiRepoConfig(
                name="personal",
                root_path=root,
                default_write_dir=default_write_dir,
            )
        }
    )
    with pytest.raises(PermissionError) as caught:
        registry.propose_or_write_sync("personal", rel_path, "replacement")
    return str(caught.value)


@pytest.mark.parametrize("live_card_id", [None, "card_live_1"])
async def test_final_card_failure_defers_and_delivery_remains_recoverable(
    tmp_path: Path, live_card_id: str | None
) -> None:
    tx = _round10b_FailingCardTransport()
    for existing_card in (None, "card_stale"):
        card = LiveStatusCardSession(
            transport=tx, channel_id="oc_task", card_id=existing_card
        )
        with pytest.raises(RuntimeError, match="unavailable"):
            await card.finalize("final")
        assert card.degraded is True
    async with _round10b_stack(tmp_path, tx=tx) as st:
        task = await _round10b_ingress(st.ledger)
        await st.ledger.set_task_status(task.task_id, TaskStatus.RUNNING)
        if live_card_id is not None:
            await st.ledger.set_live_card_id(task.task_id, live_card_id)
            refreshed_task = await st.ledger.get_task(task.task_id)
            assert refreshed_task is not None
            task = refreshed_task
        card = LiveStatusCardSession(
            transport=tx,
            channel_id="oc_task",
            thread_key=task.thread_key,
            card_id="card_stale",
        )
        owner = TaskDeliveryOwner(
            task, st.sched._deps, PreviewProgressBridge(card)
        )
        await owner.deliver(
            FinalMessage(
                final_message_id="fm_failed",
                session_id=task.session_id,
                turn=1,
                step=1,
                content="must not settle",
            )
        )
        latest = await st.ledger.get_task(task.task_id)
        assert latest is not None
        assert latest.status == TaskStatus.DONE
        assert latest.final_message_id == "fm_failed"
        assert await st.ledger.has_output_event(task.task_id, "final")
        pending = await st.ledger.list_pending_outbox()
        assert len(pending) == 1 and pending[0].attempts == 1
        recovery_tx = RecordedFeishuTransport()
        st.sched._deps.feishu_transport = recovery_tx
        await st.sched.recover()
        assert await st.ledger.list_pending_outbox() == ()
        assert any("must not settle" in t for t in recovery_tx.final_card_texts)
        if live_card_id is not None:
            assert any(
                cid == live_card_id and "must not settle" in text
                for cid, text in recovery_tx.patched_cards
            )
            assert recovery_tx.created_cards == []
        else:
            assert len(recovery_tx.created_cards) == 1


@pytest.mark.parametrize("failure_mode", ["failed", "cancelled", "exception"])
async def test_failed_turn_emits_error_and_updates_feishu_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(st.ledger)

        async def _failed_run(ctx: Any) -> TurnOutcome:
            if failure_mode == "exception":
                raise RuntimeError("provider exploded")
            return TurnOutcome(
                status=TurnStatus.FAILED
                if failure_mode == "failed"
                else TurnStatus.CANCELLED,
                session_id=ctx.session_id,
                turn=1,
                step=1,
                error=f"{failure_mode} by test",
            )

        monkeypatch.setattr(st.sched._loop, "run", _failed_run)
        if failure_mode == "exception":
            with pytest.raises(RuntimeError, match="provider exploded"):
                await st.sched._run_task(task, None)
        else:
            await st.sched._run_task(task, None)
        latest = await st.ledger.get_task(task.task_id)
        assert latest is not None and latest.status == TaskStatus.FAILED
        assert latest.live_card_id == st.tx.created_cards[0][0]
        events = await st.ledger.list_output_events(task.thread_key)
        errors = [event for event in events if event.kind == "error"]
        if failure_mode == "cancelled":
            assert errors == []
            assert all(s[2] != "error" for s in st.tx.action_card_states)
            return
        assert len(errors) == 1
        assert "💥" in errors[0].payload["text"]
        assert st.tx.action_card_states[-1][0] == "patch"
        assert st.tx.action_card_states[-1][2] == "error"
        assert "💥" in st.tx.action_card_states[-1][4]


async def test_failed_pocket_turn_uses_failure_callback_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notices: list[PocketCallbackNotice] = []

    async def _sender(notice: PocketCallbackNotice) -> None:
        notices.append(notice)

    target = ReplyTarget(
        kind=ReplyKind.POCKET_CALLBACK,
        callback_url="https://pocket.example/result",
        callback_token="token",
        notify_channel_id="oc_owner",
    )
    async with _round10b_stack(tmp_path, pocket_sender=_sender) as st:
        task = await _round10b_ingress(
            st.ledger,
            event_id="pocket:delivery_1",
            thread_key="pocket:delivery:delivery_1",
            reply_target=target,
        )

        async def _failed_run(ctx: Any) -> TurnOutcome:
            return TurnOutcome(
                status=TurnStatus.FAILED,
                session_id=ctx.session_id,
                turn=1,
                step=1,
                error="Pocket provider failed",
            )

        monkeypatch.setattr(st.sched._loop, "run", _failed_run)
        await st.sched._run_task(task, None)
        assert len(notices) == 1
        assert notices[0].target.notify_channel_id == "oc_owner"
        assert notices[0].alert_reason == "failed"
        assert "💥" in notices[0].text
        assert "Pocket provider failed" in notices[0].text
        events = await st.ledger.list_output_events(task.thread_key)
        assert [event.kind for event in events] == ["error"]


@pytest.mark.parametrize("approval_placeholder", ["task", "default", ""])
async def test_approval_resume_validates_id_and_grants_only_persisted_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approval_placeholder: str
) -> None:
    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(st.ledger)
        await st.ledger.record_report(
            task.task_id,
            ReportStatus.NEED_DECISION,
            "[NEED_DECISION] git_host_push to origin/main for '/tmp/repo' requires a server-side owner approval grant after need_decision confirmation.",
        )
        await st.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        resumed: list[str] = []

        def _fake_spawn(child: TaskRecord) -> None:
            resumed.append(child.task_id)

        monkeypatch.setattr(st.sched, "_spawn_runner", _fake_spawn)
        mismatch = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=task.thread_key,
                source="web",
                decision="approve",
                approval_id="approval_wrong",
            )
        )
        assert mismatch["error"] == "invalid_approval_id"
        assert resumed == []
        approved = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=task.thread_key,
                source="web",
                decision="approve",
                approval_id=task.task_id
                if approval_placeholder == "task"
                else approval_placeholder,
            )
        )
        assert approved["ok"] is True
        assert len(resumed) == 1 and resumed[0] != task.task_id
        resumed_task = await st.ledger.get_task(resumed[0])
        assert resumed_task is not None
        assert resumed_task.session_id == task.session_id
        assert resumed_task.pending_approval_scope == ""
        assert st.runtime._approvals.get(task.session_id) == {
            "git_host_push": 1
        }
        assert not st.runtime.has_approval(task.session_id, "lark_high_risk")
        assert st.runtime.consume_approval(task.session_id, "git_host_push")
        assert not st.runtime.consume_approval(task.session_id, "git_host_push")


async def test_real_lark_denial_grants_lark_high_risk_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _round10b_stack(tmp_path) as st:

        async def _runner(args: Sequence[str]) -> CliResult:
            del args
            return CliResult(returncode=0, stdout="{}", stderr="")

        register_lark_cli_tools(st.runtime, runner=_runner)
        denied = await st.runtime.invoke_direct(
            "lark_full", {"args": ["drive", "delete", "file_1"]}
        )
        assert denied.is_error
        task = await _round10b_ingress(st.ledger)
        await _round10b_assert_real_denial_grants_exact_scope(
            st, task, denied.content, "lark_high_risk", monkeypatch
        )


async def test_real_wiki_curate_denials_grant_wiki_curate_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _round10b_real_wiki_denial(
        tmp_path / "outside", "wiki/canonical.md", "wiki/inbox"
    )
    overwrite = _round10b_real_wiki_denial(
        tmp_path / "overwrite",
        "canonical.md",
        "",
        "---\nstate: confirmed\n---\n\noriginal",
    )
    assert outside.startswith("Unauthorized write outside 'wiki/inbox/'")
    assert overwrite.startswith("Cannot overwrite 'confirmed' page without")
    async with _round10b_stack(tmp_path) as st:
        for index, denial in enumerate((outside, overwrite)):
            task = await _round10b_ingress(
                st.ledger,
                event_id=f"feishu:om_wiki_{index}",
                thread_key=f"feishu:dm:oc_wiki_{index}",
            )
            await _round10b_assert_real_denial_grants_exact_scope(
                st, task, denial, "wiki_curate", monkeypatch
            )


async def test_scope_token_in_untrusted_prose_does_not_grant_host_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(st.ledger)
        await st.ledger.record_report(
            task.task_id,
            ReportStatus.NEED_DECISION,
            "Please approve unknown_scope for this ordinary decision",
        )
        await st.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        paused = await st.ledger.get_task(task.task_id)
        assert paused is not None and paused.pending_approval_scope == ""
        monkeypatch.setattr(st.sched, "_spawn_runner", lambda *args: None)
        result = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=task.thread_key,
                source="web",
                decision="approve",
                approval_id=task.task_id,
            )
        )
        assert result["ok"] is True
        assert st.runtime._approvals.get(task.session_id) is None


async def test_need_decision_delivery_includes_real_approval_id_in_sse(
    tmp_path: Path,
) -> None:
    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(st.ledger)
        await st.ledger.record_report(
            task.task_id,
            ReportStatus.NEED_DECISION,
            "Approve the pending operation",
        )
        owner = TaskDeliveryOwner(task, st.sched._deps)
        await owner.deliver(
            FinalMessage(
                final_message_id="fm_decision",
                session_id=task.session_id,
                turn=1,
                step=1,
                content="approval required",
            )
        )
        events = await st.ledger.list_output_events(task.thread_key)
        assert len(events) == 1
        assert events[0].kind == "need_decision"
        assert events[0].payload["approval_id"] == task.task_id


async def test_unscoped_decision_resumes_without_any_privileged_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(st.ledger)
        await st.ledger.record_report(
            task.task_id, ReportStatus.NEED_DECISION, "Choose the first option"
        )
        await st.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        monkeypatch.setattr(st.sched, "_spawn_runner", lambda *args: None)
        result = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=task.thread_key,
                source="web",
                decision="approve",
                approval_id=task.task_id,
            )
        )
        assert result["ok"] is True
        assert st.runtime._approvals.get(task.session_id) is None


async def test_consult_omits_managed_mcp_runtimes(tmp_path: Path) -> None:
    async with _round10b_stack(tmp_path) as st:
        st.sched._deps.specialist_mcp_configs = {
            str(SpecialistId.CODER): (ToolConfig(driver="unused"),)
        }
        st.sched.set_tool_disclosure("off")
        pack = st.sched._deps.packs[SpecialistId.CODER]
        task = await st.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id="parent_consult",
                origin_event_id="parent_consult",
                origin_call_id="call_consult",
                thread_key="web:consult",
                kind=TaskKind.CONSULT,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="read-only review",
            )
        )
        tools, _ = st.sched._assemble_runtime_and_config(task, pack)
        assert isinstance(tools, OutermostToolRuntime)
        assert tools._managed == ()


async def test_new_inbound_activity_unpurges_feishu_thread(
    tmp_path: Path,
) -> None:
    async with _round10b_stack(tmp_path) as st:
        first = await _round10b_ingress(st.ledger)
        await st.ledger.settle_delivered(first.task_id, "fm_first", "done")
        await st.ledger.mark_thread_purged(first.thread_key)
        assert await st.ledger.list_threads() == ()
        assert await st.ledger.list_undreamed_threads() == ()
        second = await _round10b_ingress(st.ledger, event_id="feishu:om_second")
        thread = await st.ledger.get_thread(first.thread_key)
        assert thread is not None and thread.purged_at is None
        assert [t.thread_key for t in await st.ledger.list_threads()] == [
            first.thread_key
        ]
        await st.ledger.settle_delivered(
            second.task_id, "fm_second", "done again"
        )
        undreamed = await st.ledger.list_undreamed_threads()
        assert [t.thread_key for t in undreamed] == [first.thread_key]


async def test_state_sync_listener_hydrates_persisted_live_card(
    tmp_path: Path,
) -> None:
    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(st.ledger)
        await st.ledger.set_live_card_id(task.task_id, "card_running")
        listener = FeishuStateSyncListener(
            bus=OutputEventBus(st.ledger), transport=st.tx
        )
        handled = await listener.handle_event(
            OutputEvent(
                seq=1,
                thread_key=task.thread_key,
                task_id=task.task_id,
                session_id=task.session_id,
                specialist=str(task.specialist),
                kind="state_sync",
                payload={"source": "web", "state": "interrupted"},
                created_at="now",
            )
        )
        assert handled is True
        assert st.tx.created_cards == []
        assert st.tx.patched_cards[-1][0] == "card_running"
        assert listener._thread_cards[task.thread_key] == "card_running"


async def test_state_sync_hydration_prefers_active_task_card(
    tmp_path: Path,
) -> None:
    async with _round10b_stack(tmp_path) as st:
        first = await _round10b_ingress(st.ledger)
        await st.ledger.set_live_card_id(first.task_id, "card_previous")
        await st.ledger.settle_delivered(first.task_id, "fm_previous", "done")
        active = await _round10b_ingress(st.ledger, event_id="feishu:om_active")
        await st.ledger.set_live_card_id(active.task_id, "card_active")
        listener = FeishuStateSyncListener(
            bus=OutputEventBus(st.ledger), transport=st.tx
        )
        handled = await listener.handle_event(
            OutputEvent(
                seq=1,
                thread_key=active.thread_key,
                task_id="",
                session_id="",
                specialist="",
                kind="state_sync",
                payload={"source": "web", "state": "archived"},
                created_at="now",
            )
        )
        assert handled is True
        assert st.tx.patched_cards[-1][0] == "card_active"
        assert all((card != "card_previous" for card, _ in st.tx.patched_cards))


async def test_restart_redelivery_patches_original_running_card(
    tmp_path: Path,
) -> None:
    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(st.ledger)
        await st.ledger.set_task_status(task.task_id, TaskStatus.RUNNING)
        await st.ledger.set_live_card_id(task.task_id, "card_before_restart")
        epoch, seq, _ = await st.store.attach_writer(
            task.session_id, force=True
        )
        await st.store.append(
            task.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.TURN_START, 1, 0, payload={"input_id": "e1"}
                ),
                NewEvent(
                    EventType.FINAL_MESSAGE,
                    1,
                    1,
                    payload={
                        "final_message_id": "fm_recovered",
                        "content": "recovered final",
                    },
                ),
            ],
        )
        summary = await st.sched.recover()
        assert summary.redelivered == 1
        assert st.tx.created_cards == []
        assert st.tx.patched_cards == [
            ("card_before_restart", "recovered final")
        ]
        latest = await st.ledger.get_task(task.task_id)
        assert latest is not None and latest.status == TaskStatus.DONE


async def test_stage2_purge_deletes_feishu_message_attachment_dirs(
    tmp_path: Path,
) -> None:
    attachments = AttachmentStore(tmp_path / "attachments")
    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(
            st.ledger, event_id="feishu:om_attachment"
        )
        await st.ledger.settle_delivered(task.task_id, "fm_purge", "done")
        for key in (task.session_id, task.thread_key, "om_attachment"):
            attachments.save_bytes(key, "note.txt", "text/plain", b"secret")
        await st.ledger.archive_thread(task.thread_key)
        await st.ledger.mark_thread_dreamed(task.thread_key)
        await st.ledger.mark_thread_exported(task.thread_key)
        assert await purge_eligible_threads(
            st.ledger, st.store, attachments
        ) == [task.thread_key]
        for key in (task.session_id, task.thread_key, "om_attachment"):
            assert not (attachments.root / key).exists()


async def test_post_commit_chmod_failure_does_not_fail_committed_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ledger = NikaLedger(tmp_path / "chmod.db")

    def _fail_chmod(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise OSError("simulated chmod failure")

    try:
        with monkeypatch.context() as patches:
            patches.setattr(Path, "chmod", _fail_chmod)
            with caplog.at_level(logging.WARNING, logger="nika.storage.db"):
                decision = await ledger.accept_ingress(
                    IngressEnvelope(
                        event_id="web:chmod_1",
                        source="web",
                        thread_key="web:chmod",
                        prompt="committed despite chmod failure",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
            assert decision.task is not None
            assert decision.task.status == TaskStatus.QUEUED
            persisted = await ledger.get_task(decision.task.task_id)
            assert persisted is not None
            assert not ledger._conn.in_transaction
        assert "Post-commit database chmod failed" in caplog.text
    finally:
        await ledger.close()


async def test_sqlite_wal_normal_synchronous_and_private_file_modes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "private.db"
    path.touch(mode=420)
    path.chmod(420)
    async with _round10b_stack(tmp_path) as st:
        del st
    ledger = NikaLedger(path)
    try:
        assert ledger._conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # WAL + NORMAL
        assert (
            ledger._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        )
        task = await _round10b_ingress(ledger)
        sidecars = [path, Path(f"{path}-wal"), Path(f"{path}-shm")]
        for candidate in sidecars:
            assert candidate.exists()
            candidate.chmod(420)
        await ledger.set_live_card_id(task.task_id, "card_private")
        for candidate in sidecars:
            assert stat.S_IMODE(candidate.stat().st_mode) == 384
    finally:
        await ledger.close()


def test_v2_schema_migrates_with_safe_empty_approval_scope(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy-v2.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "\n        PRAGMA user_version = 2;\n        CREATE TABLE tasks (\n            task_id TEXT PRIMARY KEY,\n            session_id TEXT NOT NULL UNIQUE,\n            parent_task_id TEXT,\n            origin_event_id TEXT,\n            origin_call_id TEXT,\n            thread_key TEXT NOT NULL,\n            kind TEXT NOT NULL,\n            specialist TEXT NOT NULL,\n            depth INTEGER NOT NULL,\n            status TEXT NOT NULL,\n            report_status TEXT,\n            prompt TEXT NOT NULL,\n            reply_target_json TEXT,\n            summary TEXT,\n            final_message_id TEXT,\n            created_at TEXT NOT NULL,\n            updated_at TEXT NOT NULL\n        );\n        CREATE TABLE threads (\n            thread_key TEXT PRIMARY KEY,\n            source TEXT NOT NULL DEFAULT 'feishu',\n            workspace TEXT,\n            active_task_id TEXT UNIQUE,\n            last_session_id TEXT,\n            last_specialist TEXT,\n            last_task_id TEXT,\n            archived_at TEXT,\n            dreamed_at TEXT,\n            exported_at TEXT,\n            purged_at TEXT,\n            last_output_seq INTEGER NOT NULL DEFAULT 0,\n            updated_at TEXT NOT NULL\n        );\n        CREATE TABLE ingress_events (\n            event_id TEXT PRIMARY KEY,\n            source TEXT NOT NULL,\n            thread_key TEXT NOT NULL,\n            task_id TEXT NOT NULL,\n            received_at TEXT NOT NULL\n        );\n        "
    )
    conn.close()
    ledger = NikaLedger(path)
    try:
        columns = {
            str(row["name"])
            for row in ledger._conn.execute("PRAGMA table_info(tasks)")
        }
        assert {
            "pending_approval_scope",
            "live_card_id",
            "async_wait",
            "reply_delivered_at",
        } <= columns
        ver = ledger._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
    finally:
        asyncio.run(ledger.close())


class _OrchestrateReviewProvider:
    def __init__(self) -> None:
        self.coder_sessions: list[str] = []
        self.coder_turns: list[list[str]] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            self.coder_sessions.append(request.session_id)
            user_texts = [
                m.content or "" for m in request.messages if m.role == "user"
            ]
            self.coder_turns.append(user_texts)
            if len(self.coder_sessions) == 1:
                summary = "draft v1 (missing edge case)"
            else:
                assert any("write fn" in t for t in user_texts), (
                    "resident session lost turn 1 history"
                )
                summary = "fixed edge case in v2"
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"r_{len(self.coder_sessions)}",
                        "report_task",
                        json.dumps({"status": "done", "summary": summary}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        if not tool_msgs:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "d_1",
                        "message_peer",
                        '{"specialist":"coder","message":"write fn","wait":true}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any("draft v1" in t for t in tool_msgs) and not any(
            "fixed edge case" in t for t in tool_msgs
        ):
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "d_2",
                        "message_peer",
                        '{"specialist":"coder","message":"补上边界情况","wait":true}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        assert any("fixed edge case in v2" in t for t in tool_msgs)
        return ModelResponse(
            content="main verified: v2 勉强过关",
            finish_reason=FinishReason.STOP,
        )


async def test_orchestrate_dispatch_returns_to_main_and_reuses_session(
    tmp_path: Path,
) -> None:
    provider = _OrchestrateReviewProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.event_bus = OutputEventBus(h.ledger)
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:orch_1",
                source="web",
                thread_key="web:orch_card",
                prompt="写个函数",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert len(provider.coder_sessions) == 2
        assert provider.coder_sessions[0] == provider.coder_sessions[1]
        assert len(provider.coder_turns) == 2
        events = await h.ledger.list_output_events("web:orch_card")
        reports = [e for e in events if e.kind == "agent_report"]
        assert len(reports) == 2
        assert all(e.specialist == "coder" for e in reports)
        finals = [e for e in events if e.kind == "final"]
        assert len(finals) == 1
        assert finals[0].specialist == "main"
        assert "勉强过关" in str(finals[0].payload)
        assert await h.ledger.get_focus_specialist("web:orch_card") == "main"


class _DefaultAsyncDispatchProvider:
    def __init__(self) -> None:
        self.release_coder = asyncio.Event()
        self.main_dispatched = asyncio.Event()
        self.immediate_receipt = ""
        self.wake_prompts: list[str] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            await self.release_coder.wait()
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_async",
                        "report_task",
                        json.dumps(
                            {"status": "done", "summary": "async work done"}
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        last = request.messages[-1].content or ""
        if "[异步回包" in last:
            self.wake_prompts.append(last)
            return ModelResponse(
                content="收口：async work done", finish_reason=FinishReason.STOP
            )
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        if tool_msgs:
            self.immediate_receipt = tool_msgs[-1]
            self.main_dispatched.set()
            return ModelResponse(
                content="已异步派单", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_async",
                    "message_peer",
                    json.dumps(
                        {"specialist": "coder", "message": "do async work"}
                    ),
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_message_peer_defaults_to_async_and_wakes_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nika.runtime.scheduler as scheduler_mod
    from nika.runtime.scheduler import MESSAGE_PEER_SPEC

    wait_schema = MESSAGE_PEER_SPEC.parameters["properties"]["wait"]
    assert "false（默认）" in str(wait_schema["description"])
    monkeypatch.setattr(scheduler_mod, "_SYNC_DISPATCH_QUEUE_GRACE_S", 0.02)
    monkeypatch.setattr(
        scheduler_mod, "_SYNC_DISPATCH_TOTAL_BUDGET_S", 0.05, raising=False
    )
    provider = _DefaultAsyncDispatchProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:async_def_1",
                source="web",
                thread_key="web:async_def_card",
                prompt="派单",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.main_dispatched.wait(), timeout=2.0)
        assert "[queued task_id=" in provider.immediate_receipt
        assert "async_fallback=true" not in provider.immediate_receipt
        child = await h.ledger.get_latest_card_agent(
            "web:async_def_card", "coder"
        )
        assert child is not None
        assert child.async_wait is True
        assert provider.wake_prompts == []

        provider.release_coder.set()
        await h.sched.drain()
        assert len(provider.wake_prompts) == 1
        assert "async work done" in provider.wake_prompts[0]


class _SwitchAndPeerHandoffProvider:
    def __init__(self) -> None:
        self.coder_sessions: list[str] = []
        self.coder_user_turns: list[list[str]] = []
        self.doc_sessions: list[str] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        user_p = request.messages[-1].content or ""
        if "你是 coder" in sys_p:
            self.coder_sessions.append(request.session_id)
            self.coder_user_turns.append(
                [m.content or "" for m in request.messages if m.role == "user"]
            )
            if "换个研究分身" in user_p:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "r_peer",
                            "report_task",
                            '{"status":"handoff","target":"doc_research",'
                            '"summary":"need doc research"}',
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"r_c{len(self.coder_sessions)}",
                        "report_task",
                        '{"status":"done","summary":"coder direct answer"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if "你是 `doc_research`" in sys_p:
            self.doc_sessions.append(request.session_id)
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_doc",
                        "report_task",
                        '{"status":"done","summary":"doc_research took over"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any(m.role == "tool" for m in request.messages):
            return ModelResponse(
                content="main summary", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_c",
                    "message_peer",
                    '{"specialist":"coder","message":"initial coding task"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_switch_routes_to_resident_session_and_peer_handoff(
    tmp_path: Path,
) -> None:
    provider = _SwitchAndPeerHandoffProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.event_bus = OutputEventBus(h.ledger)
        tk = "web:switch_card"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:sw_1",
                source="web",
                thread_key=tk,
                prompt="先写代码",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert len(provider.coder_sessions) == 1
        res = await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="web",
                target="coder",
            )
        )
        assert res["ok"] is True
        assert await h.ledger.get_focus_specialist(tk) == "coder"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:sw_2",
                source="web",
                thread_key=tk,
                prompt="再改一处",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert len(provider.coder_sessions) == 2
        assert provider.coder_sessions[0] == provider.coder_sessions[1]
        assert any(
            "initial coding task" in t for t in provider.coder_user_turns[1]
        )
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:sw_3",
                source="web",
                thread_key=tk,
                prompt="换个研究分身来聊",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert await h.ledger.get_focus_specialist(tk) == "doc_research"
        assert len(provider.doc_sessions) == 1
        events = await h.ledger.list_output_events(tk)
        finals = [
            (e.specialist, str(e.payload)) for e in events if e.kind == "final"
        ]
        assert any(
            s == "coder" and "coder direct answer" in p for s, p in finals
        )
        assert any(
            s == "doc_research" and "doc_research took over" in p
            for s, p in finals
        )


async def test_orchestrate_recover_settles_running_child_before_parent(
    tmp_path: Path,
) -> None:
    provider = _OrchestrateReviewProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:recover_card"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:rec_1",
                source="web",
                thread_key=tk,
                prompt="写个函数",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        agents = await h.ledger.get_card_agents(tk)
        assert len(agents) == 2
        coder = next(t for t in agents if str(t.specialist) == "coder")
        epoch, seq, turn = await h.sched._deps.store.attach_writer(
            coder.session_id, force=True
        )
        await h.sched._deps.store.append(
            coder.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.TURN_START,
                    turn + 1,
                    0,
                    payload={"input_id": "in_flight_child"},
                ),
                NewEvent(
                    EventType.USER_MESSAGE,
                    turn + 1,
                    0,
                    surface_op=SurfaceOp.APPEND,
                    payload={"input_id": "in_flight_child", "content": "wip"},
                ),
                NewEvent(EventType.STEP_START, turn + 1, 1, payload={}),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    turn + 1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "call_id": "call_unresolved",
                                    "name": "bash",
                                    "arguments": '{"command":"echo wip"}',
                                }
                            ],
                        }
                    },
                ),
                NewEvent(
                    EventType.TOOL_CALL,
                    turn + 1,
                    1,
                    payload={
                        "call_id": "call_unresolved",
                        "operation_id": "op_unresolved",
                        "name": "bash",
                        "arguments": '{"command":"echo wip"}',
                        "resources": [],
                    },
                ),
            ],
        )
        main_prev = next(t for t in agents if str(t.specialist) == "main")
        main_run = await h.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="web:rec_crash",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist=main_prev.specialist,
                depth=0,
                prompt="main crash wip",
                reply_target=None,
            )
        )
        coder_run = await h.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=main_run.task_id,
                origin_event_id="web:rec_crash",
                origin_call_id="call_crash",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist=coder.specialist,
                depth=0,
                prompt="coder crash wip",
                reply_target=None,
            )
        )
        await h.ledger.set_task_status(main_run.task_id, TaskStatus.RUNNING)
        await h.ledger.set_task_status(coder_run.task_id, TaskStatus.RUNNING)
        summary = await h.sched.recover_offline()
        assert summary.redelivered == 0
        coder_settled = await h.ledger.get_task(coder_run.task_id)
        assert coder_settled is not None
        assert coder_settled.status == TaskStatus.INTERRUPTED
        assert await h.ledger.get_active_task(tk) is None
        events = await h.sched._deps.store.load_surface(coder.session_id)
        repaired = [
            e
            for e in events
            if e.event_type == EventType.TOOL_RESULT
            and e.payload.get("call_id") == "call_unresolved"
        ]
        assert len(repaired) == 1


class _HangingCoderProvider:
    def __init__(self) -> None:
        self.coder_started = asyncio.Event()

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            if "先建卡" in (request.messages[-1].content or ""):
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "r_init",
                            "report_task",
                            '{"status":"done","summary":"ready"}',
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            self.coder_started.set()
            await cancel.wait()
            raise asyncio.CancelledError
        if "先建卡" in (request.messages[-1].content or ""):
            return ModelResponse(
                content="card ready", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_hang",
                    "message_peer",
                    '{"specialist":"coder","message":"long running task"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_stop_cascades_to_running_child_and_resets_focus(
    tmp_path: Path,
) -> None:
    provider = _HangingCoderProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:stop_card"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:stop_0",
                source="web",
                thread_key=tk,
                prompt="先建卡",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="web",
                target="coder",
            )
        )
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:stop_1",
                source="web",
                thread_key=tk,
                prompt="开始长任务",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.coder_started.wait(), timeout=5.0)
        assert await h.ledger.get_focus_specialist(tk) == "coder"
        assert await h.sched.stop(tk) is True
        await h.sched.drain()
        agents = await h.ledger.get_card_agents(tk)
        running = [t for t in agents if t.status == TaskStatus.RUNNING]
        assert running == []
        assert await h.ledger.get_focus_specialist(tk) == "main"
        assert await h.ledger.get_active_task(tk) is None


async def test_orchestrate_multiturn_resident_session_exports_single_record(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "nika.storage.db"
    provider = _OrchestrateReviewProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:exp_1",
                source="web",
                thread_key="web:exp_card",
                prompt="写个函数",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
    out_dir = tmp_path / "exported"
    await _export_async(db_path, out_dir)
    lines = (out_dir / "coder.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    contents = [m["content"] for m in row["messages"]]
    assert any("write fn" in c for c in contents)
    assert any("补上边界情况" in c for c in contents)


class _DirectThenMainProvider:
    def __init__(self) -> None:
        self.coder_sessions: list[str] = []
        self.coder_prompts: list[str] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        user_p = request.messages[-1].content or ""
        if "你是 coder" in sys_p:
            self.coder_sessions.append(request.session_id)
            self.coder_prompts.append(user_p)
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"r_{len(self.coder_sessions)}",
                        "report_task",
                        json.dumps(
                            {"status": "done", "summary": f"did: {user_p[:30]}"}
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any(m.role == "tool" for m in request.messages):
            return ModelResponse(
                content="main verified", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"from main goal","wait":true}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_dispatch_after_direct_chat_suppresses_external_final(
    tmp_path: Path,
) -> None:
    provider = _DirectThenMainProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.event_bus = OutputEventBus(h.ledger)
        tk = "web:direct_then_main"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:dtm_1",
                source="web",
                thread_key=tk,
                prompt="direct question",
                requested_specialist="coder",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert await h.ledger.get_focus_specialist(tk) == "coder"
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="web",
                target="main",
            )
        )
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:dtm_2",
                source="web",
                thread_key=tk,
                prompt="let main handle",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert len(provider.coder_sessions) == 2
        assert provider.coder_sessions[0] == provider.coder_sessions[1]
        events = await h.ledger.list_output_events(tk)
        coder_finals = [
            e for e in events if e.kind == "final" and e.specialist == "coder"
        ]
        coder_reports = [
            e
            for e in events
            if e.kind == "agent_report" and e.specialist == "coder"
        ]
        main_finals = [
            e for e in events if e.kind == "final" and e.specialist == "main"
        ]
        assert len(coder_finals) == 1
        assert len(coder_reports) == 1
        assert len(main_finals) == 1


class _ChildHandoffProvider:
    def __init__(self) -> None:
        self.doc_calls = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_c",
                        "report_task",
                        '{"status":"handoff","target":"doc_research",'
                        '"summary":"need doc"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if "你是 `doc_research`" in sys_p:
            self.doc_calls += 1
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_d",
                        "report_task",
                        '{"status":"done","summary":"doc answered"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any(m.role == "tool" for m in request.messages):
            return ModelResponse(
                content="handed off to doc_research",
                finish_reason=FinishReason.STOP,
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"do work"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_child_handoff_promotes_target_and_keeps_focus(
    tmp_path: Path,
) -> None:
    provider = _ChildHandoffProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.event_bus = OutputEventBus(h.ledger)
        tk = "web:child_handoff"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:ch_1",
                source="web",
                thread_key=tk,
                prompt="start",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert provider.doc_calls == 1
        assert await h.ledger.get_focus_specialist(tk) == "doc_research"
        events = await h.ledger.list_output_events(tk)
        assert any(
            e.kind == "final" and e.specialist == "doc_research" for e in events
        )


class _BlockingCoderProvider:
    def __init__(self, *, queue_followup: bool = False) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.coder_sessions: list[str] = []
        self.coder_prompts: list[str] = []
        del queue_followup

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        user_p = request.messages[-1].content or ""
        if "你是 coder" in sys_p:
            self.coder_sessions.append(request.session_id)
            self.coder_prompts.append(user_p)
            if len(self.coder_sessions) == 1:
                self.started.set()
                await self.release.wait()
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"r_{len(self.coder_sessions)}",
                        "report_task",
                        json.dumps({"status": "done", "summary": "coder ok"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any(m.role == "tool" for m in request.messages):
            return ModelResponse(
                content="main done", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"second goal"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_focus_cas_preserves_manual_switch(
    tmp_path: Path,
) -> None:
    provider = _BlockingCoderProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:cas_live"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:cas_1",
                source="web",
                thread_key=tk,
                prompt="start",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.started.wait(), timeout=5)
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="web",
                target="doc_research",
            )
        )
        provider.release.set()
        await h.sched.drain()
        assert await h.ledger.get_focus_specialist(tk) == "doc_research"


async def test_orchestrate_dispatch_busy_queue_runs_sequentially(
    tmp_path: Path,
) -> None:
    provider = _BlockingCoderProvider(queue_followup=True)
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:busy_queue"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:bq_1",
                source="web",
                thread_key=tk,
                prompt="direct first",
                requested_specialist="coder",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.started.wait(), timeout=5)
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="web",
                target="main",
            )
        )
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:bq_2",
                source="web",
                thread_key=tk,
                prompt="main please dispatch",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert len(provider.coder_sessions) == 1
        provider.release.set()
        await h.sched.drain()
        assert len(provider.coder_sessions) == 2
        assert provider.coder_sessions[0] == provider.coder_sessions[1]
        assert any("second goal" in p for p in provider.coder_prompts)


class _MainHandoffProvider:
    def __init__(self) -> None:
        self.coder_calls = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            self.coder_calls += 1
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_c",
                        "report_task",
                        '{"status":"done","summary":"coder direct"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "r_m",
                    "report_task",
                    '{"status":"handoff","target":"coder",'
                    '"summary":"talk to coder"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_main_explicit_handoff_spawns_target(
    tmp_path: Path,
) -> None:
    provider = _MainHandoffProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:main_handoff"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:mh_1",
                source="web",
                thread_key=tk,
                prompt="let coder talk to me",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert provider.coder_calls == 1
        assert await h.ledger.get_focus_specialist(tk) == "coder"


async def test_orchestrate_switch_missing_thread_returns_error(
    tmp_path: Path,
) -> None:
    provider = _DirectThenMainProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        res = await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key="web:does_not_exist",
                source="web",
                target="coder",
            )
        )
        assert res["ok"] is False


class _TwoStepCoderProvider:
    def __init__(self, tick: Callable[[], None]) -> None:
        self._tick = tick

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        has_tool = any(m.role == "tool" for m in request.messages)
        if "你是 coder" in sys_p:
            self._tick()
            if not has_tool:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "b_1", "bash", '{"command":"echo coder_step"}'
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_1",
                        "report_task",
                        '{"status":"done","summary":"two step done"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if has_tool:
            return ModelResponse(
                content="main final", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"two steps","wait":true}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_child_streams_progress_to_parent_card(
    tmp_path: Path,
) -> None:
    now = [1000.0]
    provider = _TwoStepCoderProvider(lambda: now.__setitem__(0, now[0] + 10))
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.clock = lambda: now[0]
        await h.sched.ingest(
            IngressEnvelope(
                event_id="feishu:om_card_share",
                source="feishu",
                thread_key="feishu:thread:om_card_share",
                prompt="do it",
                reply_target=ReplyTarget(
                    ReplyKind.FEISHU_CARD, channel_id="oc_room"
                ),
            )
        )
        await h.sched.drain()
        assert len(h.tx.created_cards) == 1
        patches = [
            text
            for op, _, _, _, text in h.tx.action_card_states
            if op == "patch"
        ]
        assert any("[coder]" in text for text in patches)


class _IsolationCheckProvider:
    def __init__(self) -> None:
        self.main_turn = 0
        self.coder_user_texts: list[str] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            self.coder_user_texts.extend(
                m.content or "" for m in request.messages if m.role == "user"
            )
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_c", "report_task", '{"status":"done","summary":"ok"}'
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any(m.role == "tool" for m in request.messages):
            return ModelResponse(
                content="main done", finish_reason=FinishReason.STOP
            )
        self.main_turn += 1
        if self.main_turn == 1:
            return ModelResponse(
                content="main_secret_reply_456", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"just this goal"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_first_dispatch_does_not_hydrate_main_history(
    tmp_path: Path,
) -> None:
    provider = _IsolationCheckProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:isolation"
        for eid, prompt in (
            ("web:iso_1", "user_secret_bg_123"),
            ("web:iso_2", "now dispatch"),
        ):
            await h.sched.ingest(
                IngressEnvelope(
                    event_id=eid,
                    source="web",
                    thread_key=tk,
                    prompt=prompt,
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await h.sched.drain()
        assert any("just this goal" in t for t in provider.coder_user_texts)
        assert not any(
            "user_secret_bg_123" in t for t in provider.coder_user_texts
        )
        assert not any(
            "main_secret_reply_456" in t for t in provider.coder_user_texts
        )


class _NeedDecisionChildProvider:
    def __init__(self) -> None:
        self.coder_sessions: list[str] = []
        self.coder_prompts: list[str] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        user_p = request.messages[-1].content or ""
        if "你是 coder" in sys_p:
            self.coder_sessions.append(request.session_id)
            self.coder_prompts.append(user_p)
            status = "done" if "Decision" in user_p else "need_decision"
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"r_{len(self.coder_sessions)}",
                        "report_task",
                        json.dumps({"status": status, "summary": "push auth"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any(m.role == "tool" for m in request.messages):
            return ModelResponse(
                content="waiting owner", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"deploy"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_child_need_decision_can_be_approved_by_id(
    tmp_path: Path,
) -> None:
    provider = _NeedDecisionChildProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.event_bus = OutputEventBus(h.ledger)
        tk = "web:child_decide"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:cd_1",
                source="web",
                thread_key=tk,
                prompt="deploy it",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert len(provider.coder_sessions) == 1
        evs = await h.ledger.list_output_events(tk)
        decisions = [
            e
            for e in evs
            if e.kind == "need_decision" and e.specialist == "coder"
        ]
        assert len(decisions) == 1
        approval_id = str(decisions[0].payload["approval_id"])
        res = await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                decision="approve",
                approval_id=approval_id,
            )
        )
        assert res["ok"] is True
        await h.sched.drain()
        assert len(provider.coder_sessions) == 2
        assert provider.coder_sessions[0] == provider.coder_sessions[1]
        assert any("Decision" in p for p in provider.coder_prompts)
        assert await h.ledger.get_latest_need_decision_task(tk) is None
        old_row = await h.ledger.get_task(approval_id)
        assert old_row is not None and old_row.status == TaskStatus.DONE


class _MultiBusyProvider:
    def __init__(self) -> None:
        self.coder_started = asyncio.Event()
        self.doc_started = asyncio.Event()
        self.release = asyncio.Event()

    async def _hold(self, cancel: asyncio.Event) -> None:
        t_hold = asyncio.create_task(self.release.wait())
        t_cancel = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait(
                {t_hold, t_cancel}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for t in (t_hold, t_cancel):
                t.cancel()
            await asyncio.gather(t_hold, t_cancel, return_exceptions=True)

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            self.coder_started.set()
            await self._hold(cancel)
            if cancel.is_set():
                return ModelResponse(
                    content="", finish_reason=FinishReason.CANCELLED
                )
            return ModelResponse(
                content="coder ok", finish_reason=FinishReason.STOP
            )
        if "你是 `doc_research`" in sys_p:
            self.doc_started.set()
            await self._hold(cancel)
            if cancel.is_set():
                return ModelResponse(
                    content="", finish_reason=FinishReason.CANCELLED
                )
            return ModelResponse(
                content="doc ok", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"work","wait":true}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_stop_cancels_all_card_sessions_when_focus_moves(
    tmp_path: Path,
) -> None:
    provider = _MultiBusyProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:multi_busy"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:mb_1",
                source="web",
                thread_key=tk,
                prompt="start main",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.coder_started.wait(), timeout=5)
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="web",
                target="doc_research",
            )
        )
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:mb_2",
                source="web",
                thread_key=tk,
                prompt="direct doc",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.doc_started.wait(), timeout=5)
        stopped = await h.sched.stop(tk)
        assert stopped is True
        await asyncio.wait_for(h.sched.drain(), timeout=5)
        unfinished = await h.ledger.list_unfinished_tasks()
        card_open = [
            t
            for t in unfinished
            if t.thread_key == tk and t.kind != TaskKind.CONSULT
        ]
        assert card_open == []
        assert await h.ledger.get_focus_specialist(tk) == "main"


class _DefaultHandoffProvider:
    def __init__(self) -> None:
        self.main_sessions: list[str] = []
        self.main_turn = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_c",
                        "report_task",
                        '{"status":"handoff","summary":"ask main"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        self.main_sessions.append(request.session_id)
        self.main_turn += 1
        return ModelResponse(
            content=f"main reply {self.main_turn}",
            finish_reason=FinishReason.STOP,
        )


async def test_orchestrate_default_handoff_reuses_main_session_and_emits_switch(
    tmp_path: Path,
) -> None:
    provider = _DefaultHandoffProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.event_bus = OutputEventBus(h.ledger)
        tk = "web:default_ho"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:dh_1",
                source="web",
                thread_key=tk,
                prompt="hi main",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="web",
                target="coder",
            )
        )
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:dh_2",
                source="web",
                thread_key=tk,
                prompt="hi coder",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert len(provider.main_sessions) == 2
        assert provider.main_sessions[0] == provider.main_sessions[1]
        assert await h.ledger.get_focus_specialist(tk) == "main"
        evs = await h.ledger.list_output_events(tk)
        switches = [
            str(e.payload.get("specialist"))
            for e in evs
            if e.kind == "state_sync" and e.payload.get("state") == "switched"
        ]
        assert switches[-1] == "main"


async def test_orchestrate_dispatch_is_idempotent_per_origin_call(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "idem.db")
    try:
        spec = ChildTaskSpec(
            parent_task_id="task_p",
            origin_event_id="ev_1",
            origin_call_id="call_same",
            thread_key="web:idem",
            kind=TaskKind.DISPATCH,
            specialist="coder",
            depth=0,
            prompt="do it",
        )
        t1 = await ledger.create_card_agent_task(spec)
        t2 = await ledger.create_card_agent_task(spec)
        assert t1.task_id == t2.task_id
        assert len(await ledger.list_tasks_for_thread("web:idem")) == 1
    finally:
        await ledger.close()


async def test_orchestrate_steer_emits_event_for_history_replay(
    tmp_path: Path,
) -> None:
    provider = _BlockingCoderProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.event_bus = OutputEventBus(h.ledger)
        tk = "web:steer_replay"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:sr_1",
                source="web",
                thread_key=tk,
                prompt="first",
                requested_specialist="coder",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.started.wait(), timeout=5)
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:sr_2",
                source="web",
                thread_key=tk,
                prompt="steer note replay",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        provider.release.set()
        await h.sched.drain()
        evs = await h.ledger.list_output_events(tk)
        steers = [
            e
            for e in evs
            if e.kind == "state_sync"
            and e.payload.get("state") == "steered"
            and e.specialist == "coder"
        ]
        assert len(steers) == 1
        assert steers[0].payload["text"] == "steer note replay"


class _FeishuSharedCardProvider:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.coder_started = asyncio.Event()
        self.release_coder = asyncio.Event()

    async def _coder(self, user_p: str, cancel: asyncio.Event) -> ModelResponse:
        if self.mode == "decide":
            status = "done" if "Decision" in user_p else "need_decision"
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_c",
                        "report_task",
                        json.dumps({"status": status, "summary": "need push"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if self.mode == "block":
            self.coder_started.set()
            await self.release_coder.wait()
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "r_c", "report_task", '{"status":"done","summary":"ok"}'
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt
        sys_p = request.messages[0].content or ""
        user_p = request.messages[-1].content or ""
        if "你是 coder" in sys_p:
            return await self._coder(user_p, cancel)
        if "你是 `doc_research`" in sys_p:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_d",
                        "report_task",
                        '{"status":"done","summary":"doc direct done"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if self.mode == "main_handoff":
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_m",
                        "report_task",
                        '{"status":"handoff","target":"coder",'
                        '"summary":"coder takes over"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any(m.role == "tool" for m in request.messages):
            return ModelResponse(
                content="please approve push", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"work","wait":true}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


def _feishu_ingress(tk: str, eid: str, prompt: str) -> IngressEnvelope:
    return IngressEnvelope(
        event_id=eid,
        source="feishu",
        thread_key=tk,
        prompt=prompt,
        reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, channel_id="oc_room"),
    )


async def test_orchestrate_child_need_decision_renders_feishu_approval_buttons(
    tmp_path: Path,
) -> None:
    provider = _FeishuSharedCardProvider("decide")
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "feishu:thread:om_decide"
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_d1", "deploy"))
        await h.sched.drain()
        coder = next(
            t
            for t in await h.ledger.get_card_agents(tk)
            if str(t.specialist) == "coder"
        )
        finals = [s for s in h.tx.action_card_states if s[2] == "need_decision"]
        assert len(finals) == 1
        assert finals[0][3] == coder.task_id


async def test_orchestrate_direct_chat_does_not_finalize_parent_card(
    tmp_path: Path,
) -> None:
    provider = _FeishuSharedCardProvider("block")
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "feishu:thread:om_shared"
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_s1", "start"))
        await asyncio.wait_for(provider.coder_started.wait(), timeout=5)
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="feishu",
                target="doc_research",
            )
        )
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_s2", "hi doc"))
        for _ in range(50):
            await asyncio.sleep(0.01)
        assert all(s[2] != "final" for s in h.tx.action_card_states)
        assert len(h.tx.created_cards) == 1
        provider.release_coder.set()
        await h.sched.drain()
        finals = [s for s in h.tx.action_card_states if s[2] == "final"]
        assert len(finals) == 1


async def test_orchestrate_main_explicit_handoff_finalizes_owned_card(
    tmp_path: Path,
) -> None:
    provider = _FeishuSharedCardProvider("main_handoff")
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "feishu:thread:om_mho"
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_m1", "handoff"))
        await h.sched.drain()
        assert any("coder takes over" in text for text in h.tx.final_card_texts)


async def test_orchestrate_recover_interrupts_orphan_queued_dispatch(
    tmp_path: Path,
) -> None:
    provider = _DirectThenMainProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:orphan_queued"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:oq_1",
                source="web",
                thread_key=tk,
                prompt="direct coder",
                requested_specialist="coder",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        main_task = await h.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="web:oq_main",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="main prompt",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        child = await h.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=main_task.task_id,
                origin_event_id="web:oq_main",
                origin_call_id="call_orphan",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="orphan side effect",
                reply_target=None,
            )
        )
        await h.ledger.set_task_status(main_task.task_id, TaskStatus.RUNNING)
        summary = await h.sched.recover()
        await h.sched.drain()
        assert summary.failed_interrupted >= 2
        settled_child = await h.ledger.get_task(child.task_id)
        assert settled_child is not None
        assert settled_child.status == TaskStatus.INTERRUPTED
        assert not any(
            "orphan side effect" in p for p in provider.coder_prompts
        )


async def test_run_session_continues_after_single_turn_failure(
    tmp_path: Path,
) -> None:
    from nextloop import AgentLoop

    from nika.runtime.run_queue import RunQueue

    ledger = NikaLedger(tmp_path / "rq_fail.db")
    ran: list[str] = []

    async def _run_turn(task: TaskRecord, input_id: str | None) -> None:
        del input_id
        ran.append(task.prompt)
        await ledger.set_task_status(task.task_id, TaskStatus.RUNNING)
        if task.prompt == "boom":
            raise RuntimeError("turn crashed")
        await ledger.settle_delivered(task.task_id, f"fm_{task.task_id}", "ok")

    try:
        t1 = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev1",
                origin_call_id=None,
                thread_key="web:rq",
                kind=TaskKind.INGRESS,
                specialist="coder",
                depth=0,
                prompt="boom",
            )
        )
        t2 = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev2",
                origin_call_id=None,
                thread_key="web:rq",
                kind=TaskKind.INGRESS,
                specialist="coder",
                depth=0,
                prompt="after_boom",
            )
        )
        rq = RunQueue(ledger, AgentLoop(), _run_turn)
        rq.ensure_task(t1)
        settled2 = await asyncio.wait_for(
            rq.wait_settled(t2.task_id), timeout=2
        )
        with pytest.raises(RuntimeError, match="turn crashed"):
            await asyncio.wait_for(rq.drain(), timeout=2)
        assert ran == ["boom", "after_boom"]
        assert settled2 is not None
        failed1 = await ledger.get_task(t1.task_id)
        assert failed1 is not None and failed1.status == TaskStatus.FAILED
    finally:
        await ledger.close()


class _BlockedThenResumeProvider:
    def __init__(self) -> None:
        self.sessions: list[str] = []
        self.prompts: list[str] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        user_p = request.messages[-1].content or ""
        self.sessions.append(request.session_id)
        self.prompts.append(user_p)
        status = "done" if "解锁信息" in user_p else "blocked"
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    f"r_{len(self.sessions)}",
                    "report_task",
                    json.dumps({"status": status, "summary": "waiting info"}),
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_blocked_specialist_resumes_on_followup(
    tmp_path: Path,
) -> None:
    provider = _BlockedThenResumeProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:blocked_resume"
        for eid, prompt in (
            ("web:br_1", "先做这个"),
            ("web:br_2", "给你解锁信息"),
        ):
            await h.sched.ingest(
                IngressEnvelope(
                    event_id=eid,
                    source="web",
                    thread_key=tk,
                    prompt=prompt,
                    requested_specialist="coder",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await h.sched.drain()
        assert len(provider.sessions) == 2
        assert provider.sessions[0] == provider.sessions[1]
        assert any("给你解锁信息" in p for p in provider.prompts)


class _ChildDefaultHandoffProvider:
    def __init__(self) -> None:
        self.main_finals = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_c",
                        "report_task",
                        '{"status":"handoff","summary":"out of coder scope"}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if any(m.role == "tool" for m in request.messages):
            self.main_finals += 1
            return ModelResponse(
                content="main handled directly", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    "d_1",
                    "message_peer",
                    '{"specialist":"coder","message":"do schedule","wait":true}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_orchestrate_child_default_handoff_does_not_duplicate_main_reply(
    tmp_path: Path,
) -> None:
    provider = _ChildDefaultHandoffProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        h.sched._deps.event_bus = OutputEventBus(h.ledger)
        tk = "web:child_default_ho"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:cdh_1",
                source="web",
                thread_key=tk,
                prompt="帮我定个闹钟",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await h.sched.drain()
        assert provider.main_finals == 1
        evs = await h.ledger.list_output_events(tk)
        finals = [
            e for e in evs if e.kind == "final" and e.specialist == "main"
        ]
        assert len(finals) == 1


async def test_wait_settled_does_not_busy_loop_after_wake_all(
    tmp_path: Path,
) -> None:
    from nextloop import AgentLoop

    from nika.runtime.run_queue import RunQueue

    ledger = NikaLedger(tmp_path / "wake.db")
    calls = [0]
    real_get = ledger.get_task

    async def _counting_get(task_id: str) -> TaskRecord | None:
        calls[0] += 1
        return await real_get(task_id)

    async def _noop(task: TaskRecord, input_id: str | None) -> None:
        del task, input_id

    try:
        t = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev1",
                origin_call_id=None,
                thread_key="web:wake",
                kind=TaskKind.INGRESS,
                specialist="coder",
                depth=0,
                prompt="running",
            )
        )
        await ledger.set_task_status(t.task_id, TaskStatus.RUNNING)
        ledger.get_task = _counting_get  # type: ignore[method-assign]
        rq = RunQueue(ledger, AgentLoop(), _noop)
        waiter = asyncio.create_task(rq.wait_settled(t.task_id))
        await asyncio.sleep(0.02)
        rq.wake_all()
        await asyncio.sleep(0.05)
        assert calls[0] <= 3, f"busy loop detected: {calls[0]} get_task calls"
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
    finally:
        await ledger.close()


async def test_failed_task_cannot_be_resurrected_to_running(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "resurrect.db")
    try:
        t = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev1",
                origin_call_id=None,
                thread_key="web:res",
                kind=TaskKind.INGRESS,
                specialist="coder",
                depth=0,
                prompt="stopped",
            )
        )
        await ledger.set_task_status(t.task_id, TaskStatus.FAILED)
        await ledger.set_task_status(t.task_id, TaskStatus.RUNNING)
        after = await ledger.get_task(t.task_id)
        assert after is not None and after.status == TaskStatus.FAILED
    finally:
        await ledger.close()


async def test_orchestrate_child_decision_keeps_focus_and_feishu_resume_replies(
    tmp_path: Path,
) -> None:
    provider = _FeishuSharedCardProvider("decide")
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "feishu:thread:om_keep_focus"
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_kf1", "deploy"))
        await h.sched.drain()
        assert await h.ledger.get_focus_specialist(tk) == "coder"
        coder = next(
            t
            for t in await h.ledger.get_card_agents(tk)
            if str(t.specialist) == "coder"
        )
        res = await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="feishu",
                actor_id="ou_owner",
                decision="approve",
                approval_id=coder.task_id,
            )
        )
        assert res["ok"] is True
        await h.sched.drain()
        resumed = await h.ledger.get_task(str(res["task_id"]))
        assert resumed is not None
        assert resumed.reply_target is not None
        assert resumed.reply_target.kind == ReplyKind.FEISHU_CARD
        finals = [s for s in h.tx.action_card_states if s[2] == "final"]
        assert len(finals) >= 1


async def test_orchestrate_peer_handoff_on_feishu_card_delivers_target_reply(
    tmp_path: Path,
) -> None:
    provider = _ChildHandoffProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "feishu:thread:om_peer_ho"
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_ph1", "start"))
        await h.sched.drain()
        assert provider.doc_calls == 1
        assert any("doc answered" in text for text in h.tx.final_card_texts)


class _SlowDocSharedCardProvider(_FeishuSharedCardProvider):
    def __init__(self) -> None:
        super().__init__("block")
        self.doc_started = asyncio.Event()
        self.release_doc = asyncio.Event()

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        sys_p = request.messages[0].content or ""
        if "你是 `doc_research`" in sys_p:
            self.doc_started.set()
            await self.release_doc.wait()
        return await super().complete(request, attempt=attempt, cancel=cancel)


async def test_orchestrate_direct_chat_after_card_finalized_sends_new_card(
    tmp_path: Path,
) -> None:
    provider = _SlowDocSharedCardProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "feishu:thread:om_late_doc"
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_ld1", "start"))
        await asyncio.wait_for(provider.coder_started.wait(), timeout=5)
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="feishu",
                target="doc_research",
            )
        )
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_ld2", "hi doc"))
        await asyncio.wait_for(provider.doc_started.wait(), timeout=5)
        provider.release_coder.set()
        for _ in range(200):
            if any(s[2] == "final" for s in h.tx.action_card_states):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("owner card was not finalized in time")
        provider.release_doc.set()
        await asyncio.wait_for(h.sched.drain(), timeout=5)
        assert any("doc direct done" in text for text in h.tx.final_card_texts)


async def test_orchestrate_interrupted_recovery_releases_feishu_card_owner(
    tmp_path: Path,
) -> None:
    async with _stage4_stack(tmp_path) as st:
        tk = "feishu:dm:ev_rec_own"
        mid_id = await _stage4_seed_running_task(
            st.ledger,
            st.store,
            "ev_rec_own",
            [NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "e1"})],
        )
        await st.ledger.set_live_card_id(mid_id, "card_rec_own")
        report = await st.sched.recover()
        await st.sched.drain()
        assert report.failed_interrupted == 1
        await st.sched.ingest(
            IngressEnvelope(
                event_id="ev_rec_second",
                source=IngressSource.FEISHU,
                thread_key=tk,
                prompt="second",
                reply_target=ReplyTarget(
                    ReplyKind.FEISHU_CARD, "oc_ev_rec_own"
                ),
            )
        )
        await asyncio.wait_for(st.sched.drain(), timeout=5)
        assert any("ACK:second" in t for t in st.tx.final_card_texts)


async def test_orchestrate_direct_chat_on_degraded_card_sends_new_card(
    tmp_path: Path,
) -> None:
    provider = _SlowDocSharedCardProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "feishu:thread:om_deg_doc"
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_dd1", "start"))
        await asyncio.wait_for(provider.coder_started.wait(), timeout=5)
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="feishu",
                target="doc_research",
            )
        )
        await h.sched.ingest(_feishu_ingress(tk, "feishu:om_dd2", "hi doc"))
        await asyncio.wait_for(provider.doc_started.wait(), timeout=5)
        h.sched._card_sessions[tk][1].degraded = True
        provider.release_doc.set()
        for _ in range(200):
            agents = await h.ledger.get_card_agents(tk)
            doc = next(t for t in agents if str(t.specialist) == "doc_research")
            if doc.status == TaskStatus.DONE:
                break
            await asyncio.sleep(0.01)
        provider.release_coder.set()
        await asyncio.wait_for(h.sched.drain(), timeout=5)
        assert any("doc direct done" in text for text in h.tx.final_card_texts)


async def test_session_queue_serializes_within_card_and_runs_parallel_across_cards(
    tmp_path: Path,
) -> None:
    from nextloop import AgentLoop

    from nika.runtime.run_queue import RunQueue

    ledger = NikaLedger(tmp_path / "spec_queue.db")

    @dataclass
    class _Probe:
        order: list[str]
        first_started: asyncio.Event
        release_first: asyncio.Event
        active_coders: int = 0
        max_coders: int = 0
        main_ran_while_busy: bool = False

    probe = _Probe(
        order=[],
        first_started=asyncio.Event(),
        release_first=asyncio.Event(),
    )

    async def _run_turn(task: TaskRecord, input_id: str | None) -> None:
        del input_id
        await ledger.mark_task_running(task.task_id)
        if str(task.specialist) == "main":
            probe.main_ran_while_busy = not probe.release_first.is_set()
            probe.order.append(task.prompt)
            await ledger.settle_delivered(
                task.task_id, f"fm_{task.task_id}", "ok"
            )
            return
        probe.active_coders += 1
        probe.max_coders = max(probe.max_coders, probe.active_coders)
        probe.order.append(task.prompt)
        try:
            if task.prompt == "a1":
                probe.first_started.set()
                await asyncio.wait_for(probe.release_first.wait(), timeout=2)
        finally:
            probe.active_coders -= 1
        await ledger.settle_delivered(task.task_id, f"fm_{task.task_id}", "ok")

    def _spec(
        thread_key: str, ev: str, spec: str, prompt: str
    ) -> ChildTaskSpec:
        return ChildTaskSpec(
            parent_task_id=None,
            origin_event_id=ev,
            origin_call_id=None,
            thread_key=thread_key,
            kind=TaskKind.INGRESS,
            specialist=spec,
            depth=0,
            prompt=prompt,
        )

    try:
        a1 = await ledger.create_card_agent_task(
            _spec("web:card_a", "ev_a1", "coder", "a1")
        )
        a3 = await ledger.create_card_agent_task(
            _spec("web:card_a", "ev_a3", "coder", "a3")
        )
        a2 = await ledger.create_card_agent_task(
            _spec("web:card_b", "ev_a2", "coder", "a2")
        )
        m1 = await ledger.create_card_agent_task(
            _spec("web:card_c", "ev_m1", "main", "m1")
        )
        rq = RunQueue(ledger, AgentLoop(), _run_turn)
        rq.ensure_task(a1)
        await asyncio.wait_for(probe.first_started.wait(), timeout=2)
        rq.ensure_task(a3)
        rq.ensure_task(a2)
        rq.ensure_task(m1)
        await asyncio.sleep(0.05)
        assert (
            "a1" in probe.order and "a2" in probe.order and "m1" in probe.order
        )
        assert "a3" not in probe.order
        a3_now = await ledger.get_task(a3.task_id)
        assert a3_now is not None and a3_now.status == TaskStatus.QUEUED
        assert probe.max_coders == 2
        assert probe.main_ran_while_busy is True
        probe.release_first.set()
        await asyncio.wait_for(rq.wait_settled(a3.task_id), timeout=2)
        await rq.drain()
        assert probe.order[-1] == "a3"
        assert a1.session_id == a3.session_id
        assert a1.session_id != a2.session_id
    finally:
        await ledger.close()


async def test_ledger_specialist_queue_queries_and_running_guard(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "spec_ledger.db")

    def _spec(
        thread_key: str, ev: str, spec: str, prompt: str
    ) -> ChildTaskSpec:
        return ChildTaskSpec(
            parent_task_id=None,
            origin_event_id=ev,
            origin_call_id=None,
            thread_key=thread_key,
            kind=TaskKind.INGRESS,
            specialist=spec,
            depth=0,
            prompt=prompt,
        )

    try:
        t1 = await ledger.create_card_agent_task(
            _spec("web:q_a", "q1", "coder", "first")
        )
        t2 = await ledger.create_card_agent_task(
            _spec("web:q_a", "q2", "coder", "second")
        )
        t3 = await ledger.create_card_agent_task(
            _spec("web:q_b", "q3", "coder", "other card")
        )
        assert await ledger.mark_task_running(t1.task_id) is True
        assert await ledger.get_next_queued_session_task(t1.session_id) is None
        assert await ledger.mark_task_running(t2.task_id) is False
        assert await ledger.mark_task_running(t3.task_id) is True
        queue = await ledger.list_session_queue(t1.session_id)
        assert [t.task_id for t in queue] == [t1.task_id, t2.task_id]
        await ledger.settle_delivered(t3.task_id, "fm_q3", "done")
        await ledger.settle_delivered(t1.task_id, "fm_q1", "done")
        nxt = await ledger.get_next_queued_session_task(t1.session_id)
        assert nxt is not None and nxt.task_id == t2.task_id
    finally:
        await ledger.close()


class _EnvelopeProbeProvider:
    def __init__(self) -> None:
        self.coder_calls: list[list[tuple[str, str]]] = []
        self.first_coder_started = asyncio.Event()
        self.release_first_coder = asyncio.Event()
        self.coder_turn = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 coder" in sys_p:
            self.coder_turn += 1
            snapshot = [(m.role, m.content or "") for m in request.messages[1:]]
            self.coder_calls.append(snapshot)
            if self.coder_turn == 1 and not self.release_first_coder.is_set():
                self.first_coder_started.set()
                await self.release_first_coder.wait()
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"r_{self.coder_turn}",
                        "report_task",
                        json.dumps({"status": "done", "summary": "coder done"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        user_p = request.messages[-1].content or ""
        if "dispatch" not in user_p or "peer_reply_" in user_p:
            return ModelResponse(
                content="main done", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    f"d_{len(self.coder_calls)}",
                    "message_peer",
                    '{"specialist":"coder","message":"fix retry bug"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_message_envelope_distinguishes_agent_queue_and_user_switch(
    tmp_path: Path,
) -> None:
    provider = _EnvelopeProbeProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk_a = "web:env_a"
        for eid, tk, text, spec in (
            ("web:env_a1", tk_a, "dispatch from main a", "main"),
        ):
            await h.sched.ingest(
                IngressEnvelope(
                    event_id=eid,
                    source="web",
                    thread_key=tk,
                    prompt=text,
                    requested_specialist=spec,
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
        await asyncio.wait_for(provider.first_coder_started.wait(), timeout=5)
        coder_a = await h.ledger.get_latest_card_agent(tk_a, "coder")
        assert coder_a is not None
        await h.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=coder_a.parent_task_id,
                origin_event_id="web:env_b1",
                origin_call_id="call_env_b1",
                thread_key=tk_a,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="fix retry bug",
            )
        )
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk_a,
                source="web",
                target="coder",
            )
        )
        for _ in range(50):
            open_b = await h.ledger.list_open_card_tasks(tk_a)
            if any(
                str(t.specialist) == "coder" and t.status == TaskStatus.QUEUED
                for t in open_b
            ):
                break
            await asyncio.sleep(0.01)
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:env_c2",
                source="web",
                thread_key=tk_a,
                prompt="牢大直接问一句",
                requested_specialist="coder",
                send_mode="queue",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        provider.release_first_coder.set()
        await asyncio.wait_for(h.sched.drain(), timeout=5)

        assert len(provider.coder_calls) == 3
        first_prompt = provider.coder_calls[0][0][1]
        assert "from: main（分身协作 · Web 会话「web:env_a」）" in first_prompt
        assert "report_task" in first_prompt

        second_prompt = provider.coder_calls[1][-1][1]
        assert "from: 牢大（本人直聊 · Web 会话「web:env_a」）" in second_prompt
        assert "不要调用 report_task" in second_prompt
        assert "queue: 正在处理第 1 条，后面还有 1 条排队" in second_prompt
        assert "[等待中] main" in second_prompt
        assert "[QueueReminder]" in second_prompt

        third_prompt = provider.coder_calls[2][-1][1]
        assert "from: main（分身协作 · Web 会话「web:env_a」）" in third_prompt
        assert "report_task" in third_prompt

        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk_a,
                source="web",
                target="main",
            )
        )
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:env_c3",
                source="web",
                thread_key=tk_a,
                prompt="dispatch main a followup",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(h.sched.drain(), timeout=5)
        fourth_prompt = provider.coder_calls[-1][-1][1]
        assert "from: main（分身协作 · Web 会话「web:env_a」）" in fourth_prompt
        assert "[QueueReminder]" in fourth_prompt


async def test_user_steer_into_running_specialist_is_tagged_as_boss(
    tmp_path: Path,
) -> None:
    provider = _EnvelopeProbeProvider()
    async with _stage3_harness(tmp_path, provider) as h:
        tk = "web:steer_tag"
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:st_1",
                source="web",
                thread_key=tk,
                prompt="dispatch start",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.first_coder_started.wait(), timeout=5)
        await h.sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key=tk,
                source="web",
                target="coder",
            )
        )
        await h.sched.ingest(
            IngressEnvelope(
                event_id="web:st_2",
                source="web",
                thread_key=tk,
                prompt="先停一下改别的",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        provider.release_first_coder.set()
        await asyncio.wait_for(h.sched.drain(), timeout=5)
        all_text = "\n".join(
            content for call in provider.coder_calls for _, content in call
        )
        assert "[来自 牢大（本人插话，优先响应）]" in all_text


async def test_watch_feishu_push_timeout_degrades_to_web_final(
    tmp_path: Path,
) -> None:
    from tests.support import StaticModelProvider

    class _TimeoutFeishuTransport:
        async def send_card(self, dest: str, text: str) -> None:
            raise TimeoutError(f"feishu gateway timeout for {dest}")

    provider = StaticModelProvider()
    async with _round10b_stack(tmp_path, provider=provider) as stack:
        stack.sched._deps.feishu_transport = _TimeoutFeishuTransport()  # type: ignore[assignment]
        ledger = stack.ledger
        bus = stack.sched._deps.event_bus
        assert bus is not None
        task = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="watch:w_push75:wake:1",
                origin_call_id=None,
                thread_key="watch:w_push75",
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="盯盘汇报",
                reply_target=ReplyTarget(
                    kind=ReplyKind.FEISHU_CARD,
                    channel_id="oc_home",
                    chat_id="oc_home",
                ),
            )
        )
        await ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET watch_id = ? WHERE task_id = ?",
                ("w_push75", task.task_id),
            )
        )
        await stack.sched.launch_watch_task(task)
        await asyncio.wait_for(stack.sched.drain(), timeout=5)

        settled = await ledger.get_task(task.task_id)
        assert settled is not None and settled.status == TaskStatus.DONE
        evs = await ledger.list_output_events("watch:w_push75")
        finals = [e for e in evs if e.kind == "final"]
        errors = [e for e in evs if e.kind == "error"]
        assert not errors
        assert len(finals) == 1
        assert finals[0].payload["text"].strip()
        assert "飞书推送暂时失败" in finals[0].payload["text"]


async def test_turn_crash_flushes_tail_deltas_before_error_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #90 R1 P2: crash path must flush bridge before emitting error."""
    from nextloop import PreviewEvent, PreviewKind

    from nika.runtime.events import UnifiedPreviewBridge

    async with _round10b_stack(tmp_path) as st:
        task = await _round10b_ingress(st.ledger)

        async def _crash_with_deltas(ctx: Any) -> TurnOutcome:
            bridge = ctx.preview
            assert isinstance(bridge, UnifiedPreviewBridge)
            bridge.publish(
                PreviewEvent(
                    stream_id="s",
                    seq=1,
                    session_id=ctx.session_id,
                    turn=1,
                    step=1,
                    attempt=1,
                    kind=PreviewKind.DELTA,
                    delta={"channel": "content", "delta": "warmup|"},
                )
            )
            await asyncio.sleep(0.005)
            for i in range(50):
                bridge.publish(
                    PreviewEvent(
                        stream_id="s",
                        seq=2 + i,
                        session_id=ctx.session_id,
                        turn=1,
                        step=1,
                        attempt=1,
                        kind=PreviewKind.DELTA,
                        delta={"channel": "content", "delta": f"tail{i}|"},
                    )
                )
            await asyncio.sleep(0.005)
            raise RuntimeError("provider exploded mid-stream")

        monkeypatch.setattr(st.sched._loop, "run", _crash_with_deltas)
        with pytest.raises(RuntimeError, match="provider exploded"):
            await st.sched._run_task(task, None)

        events = await st.ledger.list_output_events(task.thread_key, limit=200)
        errors = [e for e in events if e.kind == "error"]
        deltas = [e for e in events if e.kind == "text_delta"]
        assert len(errors) == 1
        assert len(deltas) == 51
        assert max(e.seq for e in deltas) < errors[0].seq, (
            "tail deltas landed after terminal error event"
        )
        joined = "".join(str(e.payload["delta"]) for e in deltas)
        assert joined == "warmup|" + "".join(f"tail{i}|" for i in range(50))
