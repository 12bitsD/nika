from __future__ import annotations

import asyncio
import logging
import sqlite3
import stat
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from nextloop import (
    CandidateRequest,
    EventType,
    FinalMessage,
    FinishReason,
    LoopConfig,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    ToolConfig,
    TurnOutcome,
    TurnStatus,
)

from nika.attachments import AttachmentStore
from nika.config import WikiRepoConfig
from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    OutputEvent,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.db import ChildTaskSpec, NikaLedger, TaskRecord
from nika.events import OutputEventBus
from nika.feishu import (
    LiveStatusCardSession,
    PreviewProgressBridge,
    RecordedFeishuTransport,
)
from nika.feishu_live import FeishuStateSyncListener
from nika.lark_tools import CliResult, register_lark_cli_tools
from nika.packs import SpecialistPack
from nika.pocket import PocketCallbackNotice
from nika.scheduler import NikaScheduler, SchedulerDeps, TaskDeliveryOwner
from nika.tools import NikaToolRuntime, OutermostToolRuntime
from nika.trace_tools import purge_eligible_threads
from nika.wiki_registry import WikiRegistry


class _EchoProvider:
    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(content="ok", finish_reason=FinishReason.STOP)


class _FailingCardTransport(RecordedFeishuTransport):
    async def send_card(self, channel_id: str, text: str) -> str:
        del channel_id, text
        raise RuntimeError("send unavailable")

    async def patch_card(self, card_id: str, text: str) -> None:
        del card_id, text
        raise RuntimeError("patch unavailable")


@dataclass
class _Stack:
    ledger: NikaLedger
    store: SQLiteEventStore
    runtime: NikaToolRuntime
    tx: RecordedFeishuTransport
    sched: NikaScheduler


@asynccontextmanager
async def _stack(
    tmp_path: Path,
    *,
    tx: RecordedFeishuTransport | None = None,
    pocket_sender: Callable[
        [PocketCallbackNotice], Awaitable[None]
    ] | None = None,
) -> AsyncIterator[_Stack]:
    db_path = tmp_path / "round10b.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    transport = tx or RecordedFeishuTransport()
    packs = {
        specialist: SpecialistPack(
            specialist=specialist,
            tools=frozenset(),
            skills=(),
            loop_config=LoopConfig(system_prompt=str(specialist)),
        )
        for specialist in (SpecialistId.MAIN, SpecialistId.CODER)
    }
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_EchoProvider(),
            runtime=runtime,
            packs=packs,
            feishu_transport=transport,
            pocket_callback_sender=pocket_sender,
            event_bus=OutputEventBus(ledger),
        )
    )
    try:
        yield _Stack(ledger, store, runtime, transport, sched)
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def _ingress(
    ledger: NikaLedger,
    *,
    event_id: str = "feishu:om_task",
    thread_key: str = "feishu:dm:oc_task",
    reply_target: ReplyTarget | None = None,
) -> TaskRecord:
    decision = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=event_id,
            source="pocket" if thread_key.startswith("pocket:") else "feishu_dm",
            thread_key=thread_key,
            prompt="perform the requested operation",
            reply_target=reply_target
            or ReplyTarget(ReplyKind.FEISHU_CARD, "oc_task"),
        )
    )
    assert decision.task is not None
    return decision.task


async def test_final_card_failure_is_raised_and_delivery_remains_recoverable(
    tmp_path: Path,
) -> None:
    tx = _FailingCardTransport()
    for existing_card in (None, "card_stale"):
        card = LiveStatusCardSession(
            transport=tx, channel_id="oc_task", card_id=existing_card
        )
        with pytest.raises(RuntimeError, match="unavailable"):
            await card.finalize("final")
        assert card.degraded is True

    async with _stack(tmp_path, tx=tx) as st:
        task = await _ingress(st.ledger)
        await st.ledger.set_task_status(task.task_id, TaskStatus.RUNNING)
        card = LiveStatusCardSession(
            transport=tx,
            channel_id="oc_task",
            thread_key=task.thread_key,
            card_id="card_stale",
        )
        owner = TaskDeliveryOwner(
            task, st.sched._deps, PreviewProgressBridge(card)
        )
        with pytest.raises(RuntimeError, match="unavailable"):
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
        assert latest.status == TaskStatus.RUNNING
        assert latest.final_message_id is None


@pytest.mark.parametrize("failure_mode", ["failed", "cancelled", "exception"])
async def test_failed_turn_emits_error_and_updates_feishu_card(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    async with _stack(tmp_path) as st:
        task = await _ingress(st.ledger)

        async def _failed_run(ctx: Any) -> TurnOutcome:
            if failure_mode == "exception":
                raise RuntimeError("provider exploded")
            return TurnOutcome(
                status=(
                    TurnStatus.FAILED
                    if failure_mode == "failed"
                    else TurnStatus.CANCELLED
                ),
                session_id=ctx.session_id,
                turn=1,
                step=1,
                error=f"{failure_mode} by test",
            )

        monkeypatch.setattr(st.sched._loop, "run", _failed_run)
        if failure_mode == "exception":
            with pytest.raises(RuntimeError, match="provider exploded"):
                await st.sched._run_task(task, None, None)
        else:
            await st.sched._run_task(task, None, None)

        latest = await st.ledger.get_task(task.task_id)
        assert latest is not None and latest.status == TaskStatus.FAILED
        assert latest.live_card_id == st.tx.created_cards[0][0]
        events = await st.ledger.list_output_events(task.thread_key)
        errors = [event for event in events if event.kind == "error"]
        assert len(errors) == 1
        assert errors[0].payload["text"].startswith("ERROR:")
        assert st.tx.action_card_states[-1][0] == "patch"
        assert st.tx.action_card_states[-1][2] == "error"
        assert st.tx.action_card_states[-1][4].startswith("ERROR:")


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
    async with _stack(tmp_path, pocket_sender=_sender) as st:
        task = await _ingress(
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
        await st.sched._run_task(task, None, None)
        assert len(notices) == 1
        assert notices[0].target.notify_channel_id == "oc_owner"
        assert notices[0].alert_reason == "failed"
        assert notices[0].text == "ERROR: Pocket provider failed"
        events = await st.ledger.list_output_events(task.thread_key)
        assert [event.kind for event in events] == ["error"]


@pytest.mark.parametrize("approval_placeholder", ["task", "default", ""])
async def test_approval_resume_validates_id_and_grants_only_persisted_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approval_placeholder: str,
) -> None:
    async with _stack(tmp_path) as st:
        task = await _ingress(st.ledger)
        await st.ledger.record_report(
            task.task_id,
            ReportStatus.NEED_DECISION,
            "[NEED_DECISION] git_host_push to origin/main for '/tmp/repo' "
            "requires a server-side owner approval grant after need_decision "
            "confirmation.",
        )
        await st.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        resumed: list[str] = []

        def _fake_spawn(
            child: TaskRecord, resume_input: str | None, input_id: str | None
        ) -> None:
            del resume_input, input_id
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
                approval_id=(
                    task.task_id
                    if approval_placeholder == "task"
                    else approval_placeholder
                ),
            )
        )
        assert approved["ok"] is True
        assert resumed == [task.task_id]
        resumed_task = await st.ledger.get_task(task.task_id)
        assert resumed_task is not None
        assert resumed_task.pending_approval_scope == ""
        assert st.runtime._approvals.get(task.session_id) == {
            "git_host_push": 1
        }
        assert not st.runtime.has_approval(task.session_id, "lark_high_risk")
        assert st.runtime.consume_approval(task.session_id, "git_host_push")
        assert not st.runtime.consume_approval(task.session_id, "git_host_push")


async def _assert_real_denial_grants_exact_scope(
    st: _Stack,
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


async def test_real_lark_denial_grants_lark_high_risk_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _stack(tmp_path) as st:
        async def _runner(args: Sequence[str]) -> CliResult:
            del args
            return CliResult(returncode=0, stdout="{}", stderr="")

        register_lark_cli_tools(st.runtime, runner=_runner)
        denied = await st.runtime.invoke_direct(
            "lark_full", {"args": ["drive", "delete", "file_1"]}
        )
        assert denied.is_error
        task = await _ingress(st.ledger)
        await _assert_real_denial_grants_exact_scope(
            st, task, denied.content, "lark_high_risk", monkeypatch
        )


def _real_wiki_denial(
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


async def test_real_wiki_curate_denials_grant_wiki_curate_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _real_wiki_denial(
        tmp_path / "outside", "wiki/canonical.md", "wiki/inbox"
    )
    overwrite = _real_wiki_denial(
        tmp_path / "overwrite",
        "canonical.md",
        "",
        "---\nstate: confirmed\n---\n\noriginal",
    )
    assert outside.startswith("Unauthorized write outside 'wiki/inbox/'")
    assert overwrite.startswith("Cannot overwrite 'confirmed' page without")
    async with _stack(tmp_path) as st:
        for index, denial in enumerate((outside, overwrite)):
            task = await _ingress(
                st.ledger,
                event_id=f"feishu:om_wiki_{index}",
                thread_key=f"feishu:dm:oc_wiki_{index}",
            )
            await _assert_real_denial_grants_exact_scope(
                st, task, denial, "wiki_curate", monkeypatch
            )


async def test_scope_token_in_untrusted_prose_does_not_grant_host_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _stack(tmp_path) as st:
        task = await _ingress(st.ledger)
        await st.ledger.record_report(
            task.task_id,
            ReportStatus.NEED_DECISION,
            "Please approve host_approved for this ordinary decision",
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
    async with _stack(tmp_path) as st:
        task = await _ingress(st.ledger)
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
    async with _stack(tmp_path) as st:
        task = await _ingress(st.ledger)
        await st.ledger.record_report(
            task.task_id, ReportStatus.NEED_DECISION, "Choose the first option"
        )
        await st.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        monkeypatch.setattr(
            st.sched, "_spawn_runner", lambda *args: None
        )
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
    async with _stack(tmp_path) as st:
        st.sched._deps.specialist_mcp_configs = {
            str(SpecialistId.CODER): (ToolConfig(driver="unused"),)
        }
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
        tools, _ = st.sched._assemble_runtime_and_config(task, pack, ())
        assert isinstance(tools, OutermostToolRuntime)
        assert tools._managed == ()


async def test_new_inbound_activity_unpurges_feishu_thread(
    tmp_path: Path,
) -> None:
    async with _stack(tmp_path) as st:
        first = await _ingress(st.ledger)
        await st.ledger.settle_delivered(first.task_id, "fm_first", "done")
        await st.ledger.mark_thread_purged(first.thread_key)
        assert await st.ledger.list_threads() == ()
        assert await st.ledger.list_undreamed_threads() == ()

        second = await _ingress(st.ledger, event_id="feishu:om_second")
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
    async with _stack(tmp_path) as st:
        task = await _ingress(st.ledger)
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
    async with _stack(tmp_path) as st:
        first = await _ingress(st.ledger)
        await st.ledger.set_live_card_id(first.task_id, "card_previous")
        await st.ledger.settle_delivered(first.task_id, "fm_previous", "done")
        active = await _ingress(st.ledger, event_id="feishu:om_active")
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
        assert all(card != "card_previous" for card, _ in st.tx.patched_cards)


async def test_restart_redelivery_patches_original_running_card(
    tmp_path: Path,
) -> None:
    async with _stack(tmp_path) as st:
        task = await _ingress(st.ledger)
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
    async with _stack(tmp_path) as st:
        task = await _ingress(st.ledger, event_id="feishu:om_attachment")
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
            with caplog.at_level(logging.WARNING, logger="nika.db"):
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


async def test_sqlite_full_synchronous_and_private_file_modes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "private.db"
    path.touch(mode=0o644)
    path.chmod(0o644)
    async with _stack(tmp_path) as st:
        del st
    ledger = NikaLedger(path)
    try:
        assert ledger._conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert ledger._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        task = await _ingress(ledger)
        sidecars = [path, Path(f"{path}-wal"), Path(f"{path}-shm")]
        for candidate in sidecars:
            assert candidate.exists()
            candidate.chmod(0o644)
        await ledger.set_live_card_id(task.task_id, "card_private")
        for candidate in sidecars:
            assert stat.S_IMODE(candidate.stat().st_mode) == 0o600
    finally:
        await ledger.close()


def test_v2_schema_migrates_with_safe_empty_approval_scope(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy-v2.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        PRAGMA user_version = 2;
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL UNIQUE,
            parent_task_id TEXT,
            origin_event_id TEXT,
            origin_call_id TEXT,
            thread_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            specialist TEXT NOT NULL,
            depth INTEGER NOT NULL,
            status TEXT NOT NULL,
            report_status TEXT,
            prompt TEXT NOT NULL,
            reply_target_json TEXT,
            summary TEXT,
            final_message_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE threads (
            thread_key TEXT PRIMARY KEY,
            source TEXT NOT NULL DEFAULT 'feishu',
            workspace TEXT,
            active_task_id TEXT UNIQUE,
            last_session_id TEXT,
            last_specialist TEXT,
            last_task_id TEXT,
            archived_at TEXT,
            dreamed_at TEXT,
            exported_at TEXT,
            purged_at TEXT,
            last_output_seq INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE ingress_events (
            event_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            thread_key TEXT NOT NULL,
            task_id TEXT NOT NULL,
            received_at TEXT NOT NULL
        );
        """
    )
    conn.close()
    ledger = NikaLedger(path)
    try:
        columns = {
            str(row["name"])
            for row in ledger._conn.execute("PRAGMA table_info(tasks)")
        }
        assert {"pending_approval_scope", "live_card_id"} <= columns
        assert ledger._conn.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        asyncio.run(ledger.close())
