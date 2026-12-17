"""P2 Slice 2: authoritative TaskStatus sets + waiting_approval snapshots."""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import signal
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from nextloop import (
    EventType,
    FinalMessage,
    NewEvent,
    SurfaceOp,
    TurnStatus,
    utc_now,
)
from nextloop.contracts import ApprovalItem, ApprovalRequest
from nextloop.events.approval import approval_requested_event

from nika.contracts import (
    TASK_EXECUTABLE_STATUSES,
    TASK_OPEN_STATUSES,
    TASK_TERMINAL_STATUSES,
    TASK_WAITING_APPROVAL_STATUSES,
    ApprovalScope,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    TaskKind,
    TaskStatus,
)
from nika.core.progress import (
    WAITING_APPROVAL_MAX_BYTES,
    ApprovalBrief,
    approval_brief_from_snapshot,
    build_approval_brief,
    encode_waiting_approval,
    native_approval_expired_from_snapshot,
)
from nika.core.tools import NikaToolRuntime
from nika.runtime.compact_ops import _busy_code, _session_has_open_task
from nika.runtime.delivery import TaskDeliveryOwner
from nika.runtime.fork_ops import commit_fork, prepare_fork
from nika.runtime.history_view import (
    HISTORY_CACHE,
    load_windowed_events,
    select_turn_window,
)
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import (
    SCHEMA_VERSION,
    ChildTaskSpec,
    NikaLedger,
    _task_status_in,
)
from nika.storage.ledger_records import TaskRecord
from nika.workspace.plan_mode import _submit_plan_impl
from tests.support import (
    STATIC_URI,
    StaticModelProvider,
    build_ledger_store,
    make_scheduler_deps,
    run_web_module,
)

RT = ReplyTarget(ReplyKind.FEISHU_CARD, "oc_p2_s2")


async def _new_task(
    ledger: NikaLedger,
    tk: str,
    eid: str,
    *,
    prompt: str = "push code",
) -> TaskRecord:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=eid,
            source="feishu_dm",
            thread_key=tk,
            prompt=prompt,
            reply_target=RT,
        )
    )
    assert dec.task is not None
    return dec.task


async def _make_nd_task(ledger: NikaLedger, tk: str, eid: str) -> TaskRecord:
    t = await _new_task(ledger, tk, eid)
    await ledger.mark_task_running(t.task_id)
    await ledger.record_report(
        t.task_id,
        ReportStatus.NEED_DECISION,
        "[NEED_DECISION] approve git push",
        approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
    )
    settled = await ledger.settle_delivered(
        t.task_id, f"msg_{eid}", "approve git push"
    )
    assert settled.status == TaskStatus.NEED_DECISION
    assert settled.waiting_approval_json
    return settled


def _sigkill_after_nd_commit(db_path: str) -> None:
    async def _run() -> None:
        storage = build_ledger_store(Path(db_path))
        ledger = storage.ledger
        t = await _new_task(ledger, "feishu:dm:oc_kill", "ev_kill")
        await ledger.mark_task_running(t.task_id)
        await ledger.set_task_status(
            t.task_id,
            TaskStatus.NEED_DECISION,
            approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
            waiting_approval_json=encode_waiting_approval(
                ApprovalBrief(
                    scope="git_host_push",
                    items=("`git_host_push` `origin/main`",),
                    detail="[NEED_DECISION] push to origin/main",
                ),
                requested_at=utc_now(),
            ),
        )
        os.kill(os.getpid(), signal.SIGKILL)

    asyncio.run(_run())


def test_task_status_sets_partition_enum_and_sql() -> None:
    exec_expected = frozenset({TaskStatus.QUEUED, TaskStatus.RUNNING})
    assert exec_expected == TASK_EXECUTABLE_STATUSES
    wait_expected = frozenset({TaskStatus.NEED_DECISION})
    assert wait_expected == TASK_WAITING_APPROVAL_STATUSES
    open_expected = frozenset(
        {TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.NEED_DECISION}
    )
    assert open_expected == TASK_OPEN_STATUSES
    term_expected = frozenset(
        {
            TaskStatus.DONE,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.BLOCKED,
        }
    )
    assert term_expected == TASK_TERMINAL_STATUSES
    assert TASK_OPEN_STATUSES.isdisjoint(TASK_TERMINAL_STATUSES)
    assert frozenset(TaskStatus) == TASK_OPEN_STATUSES | TASK_TERMINAL_STATUSES
    assert TaskStatus.BLOCKED not in TASK_OPEN_STATUSES
    assert TaskStatus.NEED_DECISION not in TASK_TERMINAL_STATUSES
    assert _task_status_in(TASK_EXECUTABLE_STATUSES) == "'queued', 'running'"
    assert _task_status_in(TASK_OPEN_STATUSES) == (
        "'queued', 'running', 'need_decision'"
    )


def test_js_task_status_sets_mirror_backend() -> None:
    out = run_web_module(
        f"import {{\n"
        f"  TASK_EXECUTABLE_STATUSES,\n"
        f"  TASK_WAITING_APPROVAL_STATUSES,\n"
        f"  TASK_OPEN_STATUSES,\n"
        f"  TASK_TERMINAL_STATUSES,\n"
        f"  OPEN_TASK_STATUS_SET,\n"
        f"  TERMINAL_TASK_STATUS_SET,\n"
        f"}} from '{STATIC_URI}task_status.js';\n"
        f"process.stdout.write(JSON.stringify({{\n"
        f"  exec: TASK_EXECUTABLE_STATUSES,\n"
        f"  wait: TASK_WAITING_APPROVAL_STATUSES,\n"
        f"  open: TASK_OPEN_STATUSES,\n"
        f"  term: TASK_TERMINAL_STATUSES,\n"
        f"  openHasStopped: OPEN_TASK_STATUS_SET.has('stopped'),\n"
        f"  termHasStopped: TERMINAL_TASK_STATUS_SET.has('stopped'),\n"
        f"}}));\n"
    )
    assert out["exec"] == ["queued", "running"]
    assert out["wait"] == ["need_decision"]
    assert out["open"] == ["queued", "running", "need_decision"]
    assert sorted(out["term"]) == sorted(
        ["done", "failed", "interrupted", "blocked"]
    )
    assert out["openHasStopped"] is False
    assert out["termHasStopped"] is False


async def test_blocked_is_terminal_across_card_subtree_and_cas(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "fsm.db")
    ledger = storage.ledger
    try:
        tk = "feishu:dm:oc_blocked"
        root = await _new_task(ledger, tk, "ev_root")
        await ledger.mark_task_running(root.task_id)
        await ledger.record_report(
            root.task_id, ReportStatus.BLOCKED, "waiting external API"
        )
        await ledger.settle_delivered(root.task_id, "fm_root", "blocked")
        child = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=root.task_id,
                origin_event_id="ev_child",
                origin_call_id="c1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="blocked child",
                reply_target=RT,
            )
        )
        await ledger.mark_task_running(child.task_id)
        await ledger.set_task_status(child.task_id, TaskStatus.BLOCKED)

        open_ids = {t.task_id for t in await ledger.list_open_card_tasks(tk)}
        assert root.task_id not in open_ids
        assert child.task_id not in open_ids

        cancelled = await ledger.cancel_open_card_tasks_detailed(tk)
        assert cancelled == ()
        tree_cancelled = await ledger.cancel_dispatch_tree(
            root.task_id, thread_key=tk
        )
        assert tree_cancelled[1] == ()

        for target in (
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.DONE,
            TaskStatus.NEED_DECISION,
        ):
            assert await ledger.set_task_status(root.task_id, target) is False
        assert (
            await ledger.record_report(root.task_id, ReportStatus.DONE, "late")
            is False
        )

        for tid in (root.task_id, child.task_id):
            row = await ledger.get_task(tid)
            assert row is not None
            assert row.status == TaskStatus.BLOCKED
            assert row.stop_reason == ""
        settled_ids = {t.task_id for t in await ledger.list_settled_tasks()}
        assert {root.task_id, child.task_id} <= settled_ids
        assert await ledger.list_unfinished_tasks() == ()
    finally:
        await storage.close()


async def test_blocked_compact_history_and_fork_semantics(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "compact_fork.db"
    storage = build_ledger_store(db_path)
    ledger, store = storage.ledger, storage.store
    HISTORY_CACHE._items.clear()
    HISTORY_CACHE.hits = 0
    try:
        tk = "feishu:dm:oc_hist"
        tasks: list[TaskRecord] = []
        for idx in range(25):
            t = await _new_task(ledger, tk, f"ev_h_{idx}", prompt=f"p{idx}")
            await ledger.mark_task_running(t.task_id)
            if idx in (2, 24):
                await ledger.record_report(
                    t.task_id, ReportStatus.BLOCKED, f"blocked {idx}"
                )
                await ledger.settle_delivered(
                    t.task_id, f"fm_{idx}", f"blocked {idx}"
                )
            else:
                await ledger.settle_delivered(t.task_id, f"fm_{idx}", "ok")
            await ledger.append_output_event(
                thread_key=tk,
                task_id=t.task_id,
                session_id=t.session_id,
                specialist="main",
                kind="task_started",
                payload={"prompt": f"p{idx}", "kind": "ingress"},
            )
            await ledger.append_output_event(
                thread_key=tk,
                task_id=t.task_id,
                session_id=t.session_id,
                specialist="main",
                kind="final",
                payload={"text": f"out {idx}"},
            )
            refreshed = await ledger.get_task(t.task_id)
            assert refreshed is not None
            tasks.append(refreshed)

        # Write minimal session events so the thread is forkable.
        sid = tasks[-1].session_id
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        await store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(EventType.TURN_START, turn=1, step=0, payload={}),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    turn=1,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {"role": "assistant", "content": "done"}
                    },
                ),
                NewEvent(
                    EventType.TURN_END,
                    turn=1,
                    step=1,
                    payload={"status": "succeeded"},
                ),
            ],
        )

        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        sched = NikaScheduler(deps)
        blocked_sid = tasks[24].session_id
        assert await _session_has_open_task(sched, tk, blocked_sid) is False
        assert await _busy_code(sched, tk, blocked_sid) is None

        kept, total, has_more = select_turn_window(tasks, turn_limit=20)
        kept_ids = {t.task_id for t in kept}
        assert total == 25 and has_more is True
        assert tasks[2].task_id not in kept_ids
        assert tasks[24].task_id in kept_ids

        misses_before = HISTORY_CACHE.misses
        await load_windowed_events(ledger, tk, [tasks[2]])
        misses_after_first = HISTORY_CACHE.misses
        assert misses_after_first > misses_before
        hits_before = HISTORY_CACHE.hits
        await load_windowed_events(ledger, tk, [tasks[2]])
        assert HISTORY_CACHE.misses == misses_after_first
        assert HISTORY_CACHE.hits > hits_before

        plan = prepare_fork(db_path, tk)
        result = commit_fork(db_path, plan, idempotency_key="fork-p2s2")
        raw = sqlite3.connect(db_path)
        try:
            cloned_statuses = {
                r[0]
                for r in raw.execute(
                    "SELECT status FROM tasks WHERE thread_key = ?",
                    (result.thread_key,),
                )
            }
            snapshots = list(
                raw.execute(
                    "SELECT waiting_approval_json FROM tasks "
                    "WHERE thread_key = ?",
                    (result.thread_key,),
                )
            )
        finally:
            raw.close()
        assert "blocked" in cloned_statuses
        assert all(r[0] == "" for r in snapshots)
    finally:
        await storage.close()


async def test_settled_excludes_need_decision_and_detached_wake_kept(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "settled.db")
    ledger = storage.ledger
    try:
        tk = "feishu:dm:oc_settled"
        parent = await _new_task(ledger, tk, "ev_parent")
        await ledger.mark_task_running(parent.task_id)
        child_nd = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_c_nd",
                origin_call_id="call_nd",
                thread_key="web:detached_nd",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="nd child",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        child_blk = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_c_blk",
                origin_call_id="call_blk",
                thread_key="web:detached_blk",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="blk child",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await ledger.promote_dispatch_async(child_nd.task_id)
        await ledger.promote_dispatch_async(child_blk.task_id)
        await ledger.mark_task_running(child_nd.task_id)
        await ledger.set_task_status(child_nd.task_id, TaskStatus.NEED_DECISION)
        await ledger.mark_task_running(child_blk.task_id)
        await ledger.set_task_status(child_blk.task_id, TaskStatus.BLOCKED)
        await ledger.settle_delivered(parent.task_id, "fm_parent", "done")

        settled_ids = {t.task_id for t in await ledger.list_settled_tasks()}
        assert child_blk.task_id in settled_ids
        assert parent.task_id in settled_ids
        assert child_nd.task_id not in settled_ids
        unfinished_ids = {
            t.task_id for t in await ledger.list_unfinished_tasks()
        }
        assert child_nd.task_id not in unfinished_ids

        unwoken = await ledger.list_unwoken_detached_children()
        unwoken_ids = {child.task_id for child, _ in unwoken}
        assert {child_nd.task_id, child_blk.task_id} <= unwoken_ids
    finally:
        await storage.close()


def test_snapshot_codec_roundtrip_validation_and_size_cap() -> None:
    original = ApprovalBrief(
        scope="git_host_push",
        items=("`git_host_push` `origin/main`", "`bash` `pytest`"),
        expires_at="2030-01-01T00:00:00+00:00",
        detail="[NEED_DECISION] push",
        kind="plan",
        data={"goal": "ship", "steps": ["test", "push"]},
    )
    raw = encode_waiting_approval(original, requested_at="2029-12-31T00:00:00Z")
    decoded = approval_brief_from_snapshot(raw)
    assert decoded == original
    assert json.loads(raw)["version"] == 1

    for bad in (
        "",
        "not-json",
        "[]",
        json.dumps({**json.loads(raw), "version": 2}),
        json.dumps({**json.loads(raw), "version": True}),
        json.dumps({**json.loads(raw), "items": [123]}),
        json.dumps({**json.loads(raw), "data": "oops"}),
        json.dumps({**json.loads(raw), "expires_at": 42}),
    ):
        assert approval_brief_from_snapshot(bad) is None
        assert native_approval_expired_from_snapshot(bad) is None

    huge = ApprovalBrief(
        scope="git_host_push",
        items=tuple(f"item-{i}-" + "x" * 400 for i in range(80)),
        detail="keep this approval reason",
        data={"blob": "y" * 30000},
    )
    capped = encode_waiting_approval(huge, requested_at=utc_now())
    assert len(capped.encode("utf-8")) <= WAITING_APPROVAL_MAX_BYTES
    capped_brief = approval_brief_from_snapshot(capped)
    assert capped_brief is not None
    assert capped_brief.detail == "keep this approval reason"
    assert capped_brief.scope == "git_host_push"


async def test_plan_entry_persists_snapshot_without_store_scan(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "plan.db")
    ledger, store = storage.ledger, storage.store
    try:
        await ledger.set_thread_execution_mode("feishu:dm:oc_plan", "plan")
        t = await _new_task(ledger, "feishu:dm:oc_plan", "ev_plan")
        await ledger.mark_task_running(t.task_id)
        runtime = NikaToolRuntime()
        runtime.bind_session(
            SessionIdentity(t.session_id, t.task_id, "main", TaskKind.INGRESS)
        )
        res = await _submit_plan_impl(
            runtime,
            ledger,
            {
                "background": "ctx",
                "goal": "Deploy API safely",
                "files": ["deploy/api.yaml"],
                "steps": ["run pytest", "kubectl apply"],
                "verification": ["curl /healthz"],
                "risks": ["brief downtime"],
            },
            SimpleNamespace(session_id=t.session_id),  # type: ignore[arg-type]
        )
        assert res.is_error is False
        row = await ledger.get_task(t.task_id)
        assert row is not None and row.status == TaskStatus.NEED_DECISION
        snap = approval_brief_from_snapshot(row.waiting_approval_json)
        assert snap is not None and snap.kind == "plan"
        assert snap.scope == "Deploy API safely"
        assert any("kubectl apply" in item for item in snap.items)

        async def _forbidden(*args: object, **kwargs: object) -> None:
            raise AssertionError("store IO must not run on snapshot hit")

        store.load_surface = _forbidden  # type: ignore[method-assign, assignment]
        store.load_recovery = _forbidden  # type: ignore[method-assign, assignment]
        brief = await build_approval_brief(row, store)
        assert brief == snap
    finally:
        await storage.close()


async def test_native_approval_entry_snapshot_and_o1_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = build_ledger_store(tmp_path / "native.db")
    ledger, store = storage.ledger, storage.store
    try:
        t = await _new_task(ledger, "feishu:dm:oc_native", "ev_native")
        await ledger.mark_task_running(t.task_id)
        epoch, seq, _ = await store.attach_writer(t.session_id, force=True)
        req = ApprovalRequest(
            approval_id="appr_1",
            origin_turn=1,
            origin_step=1,
            items=(
                ApprovalItem(
                    operation_id="op_1",
                    call_id="call_1",
                    name="git_host_push",
                    canonical_arguments='{"branch":"main"}',
                    policy_version="1",
                    schema_version="1",
                ),
            ),
        )
        await store.append(
            t.session_id, epoch, seq + 1, [approval_requested_event(req)]
        )
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        sched = NikaScheduler(deps)
        await sched._finalize_non_delivered_outcome(
            t.task_id, TurnStatus.APPROVAL_PENDING
        )
        latest = await ledger.get_task(t.task_id)
        assert latest is not None and latest.status == TaskStatus.NEED_DECISION
        snap = approval_brief_from_snapshot(latest.waiting_approval_json)
        assert snap is not None
        assert any("git_host_push" in item for item in snap.items)

        # Point expiry into the past inside the persisted snapshot; expiry
        # check must succeed with store.load_recovery raising.
        expired_raw = encode_waiting_approval(
            ApprovalBrief(
                items=snap.items,
                expires_at=(
                    datetime.now(UTC) - timedelta(minutes=5)
                ).isoformat(),
            ),
            requested_at=utc_now(),
        )
        ledger._conn.execute(
            "UPDATE tasks SET waiting_approval_json = ? WHERE task_id = ?",
            (expired_raw, t.task_id),
        )
        ledger._conn.commit()
        expired_task = await ledger.get_task(t.task_id)
        assert expired_task is not None

        async def _boom(*args: object, **kwargs: object) -> None:
            raise AssertionError("load_recovery forbidden on snapshot hit")

        monkeypatch.setattr(store, "load_surface", _boom)
        monkeypatch.setattr(store, "load_recovery", _boom)
        assert await sched._check_native_approval_expired(expired_task) is True

        future_raw = encode_waiting_approval(
            ApprovalBrief(
                items=snap.items,
                expires_at=(
                    datetime.now(UTC) + timedelta(minutes=5)
                ).isoformat(),
            ),
            requested_at=utc_now(),
        )
        assert native_approval_expired_from_snapshot(future_raw) is False
    finally:
        await storage.close()


async def test_delivery_entry_survives_compaction_and_zero_sql_scan(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "deliver.db")
    ledger, store = storage.ledger, storage.store
    try:
        tk = "feishu:dm:oc_deliver"
        t = await _new_task(ledger, tk, "ev_deliver")
        await ledger.mark_task_running(t.task_id)
        epoch, seq, _ = await store.attach_writer(t.session_id, force=True)
        await store.append(
            t.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.TOOL_CALL,
                    turn=1,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "call_id": "cpush",
                                    "name": "git_host_push",
                                    "arguments": json.dumps(
                                        {"repo_path": "nika", "branch": "main"}
                                    ),
                                }
                            ],
                        }
                    },
                ),
                NewEvent(
                    EventType.TOOL_RESULT,
                    turn=1,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "tool",
                            "tool_call_id": "cpush",
                            "content": "[NEED_DECISION] push requires approval",
                        }
                    },
                ),
            ],
        )
        seq += 2
        denial_seq = seq
        await ledger.record_report(
            t.task_id,
            ReportStatus.NEED_DECISION,
            "请确认是否推送",
            approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
        )
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        running_task = await ledger.get_task(t.task_id)
        assert running_task is not None
        owner = TaskDeliveryOwner(running_task, deps)
        await owner.deliver(
            FinalMessage(
                final_message_id="fm_deliver",
                session_id=t.session_id,
                content="请确认是否推送",
                turn=1,
                step=3,
            )
        )
        row = await ledger.get_task(t.task_id)
        assert row is not None and row.status == TaskStatus.NEED_DECISION
        snap_before = approval_brief_from_snapshot(row.waiting_approval_json)
        assert snap_before is not None
        assert any("git_host_push" in item for item in snap_before.items)

        # Compact away the denial AFTER settle (Probe B2); snapshot must keep
        # the concrete push command even though the live surface lost it.
        await store.append(
            t.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.COMPACTION,
                    turn=1,
                    step=4,
                    surface_op=SurfaceOp.EPOCH,
                    payload={
                        "retained_from_seq": denial_seq + 1,
                        "message": {"role": "user", "content": "[summary]"},
                    },
                )
            ],
        )

        scanned: list[int] = []
        raw_store = storage.raw_store
        assert raw_store is not None
        orig_read = raw_store._read_rows_locked

        def _spy(sql: str, params: tuple = ()) -> list:
            rows = orig_read(sql, params)
            if "session_events" in sql:
                scanned.append(len(rows))
            return rows

        raw_store._read_rows_locked = _spy  # type: ignore[method-assign, assignment]
        brief = await build_approval_brief(row, store)
        assert scanned == []
        assert brief.scope == "git_host_push"
        assert any("git_host_push" in item for item in brief.items)
    finally:
        await storage.close()


def test_sigkill_after_need_decision_commit_keeps_snapshot(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "kill.db"
    ctx = mp.get_context("spawn")
    proc = ctx.Process(target=_sigkill_after_nd_commit, args=(str(db_file),))
    proc.start()
    proc.join(timeout=20)
    assert proc.exitcode == -signal.SIGKILL

    async def _verify() -> None:
        storage = build_ledger_store(db_file)
        try:
            rows = await storage.ledger.list_attention_tasks()
            assert len(rows) == 1
            row = rows[0]
            assert row.status == TaskStatus.NEED_DECISION
            brief = approval_brief_from_snapshot(row.waiting_approval_json)
            assert brief is not None
            assert brief.items == ("`git_host_push` `origin/main`",)
            assert brief.scope == "git_host_push"
        finally:
            await storage.close()

    asyncio.run(_verify())


@pytest.mark.parametrize(
    "exit_mode",
    [
        "approve",
        "reject",
        "resume_decision",
        "cancel_card",
        "cancel_tree",
        "cancel_if_open",
        "set_failed",
        "set_interrupted",
    ],
)
async def test_exit_paths_clear_snapshot_scope_and_report_status(
    tmp_path: Path, exit_mode: str
) -> None:
    storage = build_ledger_store(tmp_path / f"exit_{exit_mode}.db")
    ledger = storage.ledger
    try:
        tk = f"feishu:dm:oc_exit_{exit_mode}"
        t = await _make_nd_task(ledger, tk, f"ev_{exit_mode}")
        if exit_mode == "cancel_tree":
            child = await ledger.create_child_task(
                ChildTaskSpec(
                    parent_task_id=t.task_id,
                    origin_event_id="ev_tree_child",
                    origin_call_id="call_tree",
                    thread_key=tk,
                    kind=TaskKind.DISPATCH,
                    specialist="coder",
                    depth=1,
                    prompt="child",
                    reply_target=RT,
                )
            )
            await ledger.mark_task_running(child.task_id)
            await ledger.set_task_status(
                child.task_id,
                TaskStatus.NEED_DECISION,
                approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
            )
            fetched = await ledger.get_task(child.task_id)
            assert fetched is not None
            t = fetched
        assert approval_brief_from_snapshot(t.waiting_approval_json) is not None

        if exit_mode in ("approve", "reject"):
            decided = await ledger.decide_approval_task(
                thread_key=tk,
                approval_task_id=t.task_id,
                latch_event_id=f"latch_{exit_mode}",
                action="decide",
                source="feishu_dm",
                decision=exit_mode,
                prompt=f"[Decision: {exit_mode}]",
                granted_scope=t.pending_approval_scope,
            )
            assert decided[0].get("ok") is True
        elif exit_mode == "resume_decision":
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_resume",
                    source="feishu_dm",
                    thread_key=tk,
                    prompt="wait check tests first",
                    reply_target=RT,
                )
            )
            assert dec.action.value == "resume_decision"
        elif exit_mode == "cancel_card":
            await ledger.cancel_open_card_tasks_detailed(tk)
        elif exit_mode == "cancel_tree":
            await ledger.cancel_dispatch_tree(t.task_id, thread_key=tk)
        elif exit_mode == "cancel_if_open":
            await ledger.cancel_task_if_open(t.task_id)
        elif exit_mode == "set_failed":
            await ledger.set_task_status(t.task_id, TaskStatus.FAILED)
        elif exit_mode == "set_interrupted":
            await ledger.set_task_status(t.task_id, TaskStatus.INTERRUPTED)

        row = await ledger.get_task(t.task_id)
        assert row is not None
        assert row.status != TaskStatus.NEED_DECISION
        assert row.waiting_approval_json == ""
        assert row.pending_approval_scope == ""
        assert row.report_status is None
        if exit_mode != "approve":
            assert row.granted_approval_scope == ""
    finally:
        await storage.close()


async def test_30_way_concurrent_decision_and_stop_race_is_clean(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "race.db")
    ledger = storage.ledger
    try:
        for idx in range(30):
            tk = f"feishu:dm:oc_race_{idx}"
            t = await _make_nd_task(ledger, tk, f"ev_race_{idx}")
            env = IngressEnvelope(
                event_id=f"ev_race_msg_{idx}",
                source="feishu_dm",
                thread_key=tk,
                prompt="hold on",
                reply_target=RT,
            )
            coros = [
                ledger.accept_ingress(env),
                ledger.decide_approval_task(
                    thread_key=tk,
                    approval_task_id=t.task_id,
                    latch_event_id=f"la_{idx}",
                    action="decide",
                    source="feishu_dm",
                    decision="approve",
                    prompt="[Decision: approve]",
                    granted_scope=t.pending_approval_scope,
                ),
                ledger.decide_approval_task(
                    thread_key=tk,
                    approval_task_id=t.task_id,
                    latch_event_id=f"lr_{idx}",
                    action="decide",
                    source="feishu_dm",
                    decision="reject",
                    prompt="[Decision: reject]",
                ),
                ledger.cancel_open_card_tasks_detailed(tk),
            ]
            order = [0, 1, 2, 3]
            import random

            random.Random(idx).shuffle(order)
            await asyncio.gather(*(coros[k] for k in order))
            row = await ledger.get_task(t.task_id)
            assert row is not None
            assert row.status in TASK_TERMINAL_STATUSES
            assert row.waiting_approval_json == ""
            assert row.pending_approval_scope == ""
            assert row.report_status is None
            assert (
                approval_brief_from_snapshot(row.waiting_approval_json) is None
            )
            # Consume or clear any grant left by an approve-then-stop race.
            leftover = await ledger.consume_task_grant_on_close(t.task_id)
            assert leftover == ""
            open_rows = await ledger.list_open_card_tasks(tk)
            assert all(r.task_id != t.task_id for r in open_rows)
    finally:
        await storage.close()


async def test_v15_to_v16_migration_and_legacy_empty_snapshot_fallback(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "v15.db"
    storage = build_ledger_store(db_file)
    ledger, store = storage.ledger, storage.store
    t = await _new_task(ledger, "feishu:dm:oc_v15", "ev_v15")
    await ledger.mark_task_running(t.task_id)
    epoch, seq, _ = await store.attach_writer(t.session_id, force=True)
    await store.append(
        t.session_id,
        epoch,
        seq + 1,
        [
            NewEvent(
                EventType.TOOL_CALL,
                turn=1,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "cv15",
                                "name": "git_host_push",
                                "arguments": '{"branch":"main"}',
                            }
                        ],
                    }
                },
            ),
            NewEvent(
                EventType.TOOL_RESULT,
                turn=1,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": {
                        "role": "tool",
                        "tool_call_id": "cv15",
                        "content": "[NEED_DECISION] approve push",
                    }
                },
            ),
        ],
    )
    await ledger.record_report(
        t.task_id,
        ReportStatus.NEED_DECISION,
        "[NEED_DECISION] approve push",
        approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
    )
    await ledger.set_task_status(t.task_id, TaskStatus.NEED_DECISION)
    legacy_brief = await build_approval_brief(
        SimpleNamespace(
            session_id=t.session_id,
            summary="[NEED_DECISION] approve push",
            pending_approval_scope="git_host_push",
            plan_json="",
            waiting_approval_json="",
        ),
        store,
    )
    assert any("git_host_push" in item for item in legacy_brief.items)
    await storage.close()

    raw = sqlite3.connect(db_file)
    raw.execute("ALTER TABLE tasks DROP COLUMN waiting_approval_json")
    raw.execute("PRAGMA user_version = 15")
    raw.commit()
    raw.close()

    upgraded = build_ledger_store(db_file)
    try:
        ver = upgraded.ledger._conn.execute(
            "PRAGMA user_version"
        ).fetchone()[0]
        assert SCHEMA_VERSION == 22 and ver == SCHEMA_VERSION
        cols = {
            r[1]
            for r in upgraded.ledger._conn.execute("PRAGMA table_info(tasks)")
        }
        assert "waiting_approval_json" in cols
        migrated = await upgraded.ledger.get_task(t.task_id)
        assert migrated is not None
        assert migrated.status == TaskStatus.NEED_DECISION
        assert migrated.waiting_approval_json == ""
        replayed = await build_approval_brief(migrated, upgraded.store)
        assert replayed.items == legacy_brief.items
        assert replayed.scope == legacy_brief.scope
        assert any("git_host_push" in item for item in replayed.items)
    finally:
        await upgraded.close()


async def test_write_lock_never_performs_store_io(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "lock_io.db")
    ledger, store = storage.ledger, storage.store
    violations: list[str] = []
    try:
        spied = ("load_surface", "load_recovery", "append", "attach_writer")
        for name in spied:
            orig = getattr(store, name)

            def _wrap(*args: object, _orig=orig, _name=name, **kw: object):
                if ledger._conn.in_transaction:
                    violations.append(_name)
                return _orig(*args, **kw)

            setattr(store, name, _wrap)

        for idx, mode in enumerate(("status_fallback", "settle", "plan")):
            t = await _new_task(ledger, f"feishu:dm:oc_lock_{idx}", f"ev_{idx}")
            await ledger.mark_task_running(t.task_id)
            if mode == "status_fallback":
                await ledger.set_task_status(
                    t.task_id,
                    TaskStatus.NEED_DECISION,
                    approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
                )
            elif mode == "settle":
                await ledger.record_report(
                    t.task_id,
                    ReportStatus.NEED_DECISION,
                    "[NEED_DECISION] confirm",
                    approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
                )
                await ledger.settle_delivered(t.task_id, f"fm_{idx}", "confirm")
            else:
                await ledger.mark_task_plan_pending(
                    t.task_id, json.dumps({"goal": "g", "steps": ["s"]})
                )
            row = await ledger.get_task(t.task_id)
            assert row is not None
            assert (
                approval_brief_from_snapshot(row.waiting_approval_json)
                is not None
            )
        assert violations == []
    finally:
        await storage.close()


async def test_comm_harness_collects_need_decision_only_card(
    tmp_path: Path,
) -> None:
    from nika.eval.rsi.comm_harness import _collect_comm_artifacts

    storage = build_ledger_store(tmp_path / "comm_nd.db")
    ledger, store = storage.ledger, storage.store
    try:
        tk = "feishu:dm:oc_comm_nd"
        parent = await _new_task(ledger, tk, "ev_comm_parent")
        await ledger.mark_task_running(parent.task_id)
        child = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_comm_child",
                origin_call_id="call_comm",
                thread_key="web:comm_nd_only",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="review diff",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await ledger.mark_task_running(child.task_id)
        await ledger.set_task_status(
            child.task_id,
            TaskStatus.NEED_DECISION,
            approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
        )
        await ledger.settle_delivered(parent.task_id, "fm_cp", "dispatched")
        assert child.task_id not in {
            t.task_id for t in await ledger.list_settled_tasks()
        }
        artifacts = await _collect_comm_artifacts(
            ledger, store, {"hard_mode": "1"}
        )
        all_recs = json.loads(artifacts.setup_meta["comm_all_turns_json"])
        by_id = {r["task_id"]: r for r in all_recs}
        assert child.task_id in by_id
        assert by_id[child.task_id]["status"] == "need_decision"
    finally:
        await storage.close()


async def test_history_wal_snapshot_board_excludes_settled_blocked(
    tmp_path: Path,
) -> None:
    import httpx

    from nika.im.feishu import FeishuAdapter
    from nika.runtime.events import OutputEventBus
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app

    storage = build_ledger_store(tmp_path / "hist_board.db")
    ledger = storage.ledger
    try:
        tk = "web:hist_board_fsm"
        parent = await _new_task(ledger, tk, "ev_hb_parent")
        await ledger.mark_task_running(parent.task_id)
        blocked_child = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_hb_blk",
                origin_call_id="call_hb_blk",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="audit blocked slice",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await ledger.mark_task_running(blocked_child.task_id)
        assert await ledger.set_task_status(
            blocked_child.task_id, TaskStatus.BLOCKED
        )
        open_child = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_hb_open",
                origin_call_id="call_hb_open",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="eval",
                depth=1,
                prompt="run open probe",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await ledger.settle_delivered(parent.task_id, "fm_hb", "dispatched")
        expected_open = {
            t.task_id for t in await ledger.list_open_card_tasks(tk)
        }
        assert expected_open == {open_child.task_id}

        app = create_http_app(
            HttpDaemonDeps(
                feishu_adapter=FeishuAdapter(
                    scheduler=SimpleNamespace(),
                    allowlist=frozenset({"ou_owner"}),
                ),
                auth=SingleUserAuth.from_plaintext("pw"),
                ledger=ledger,
                event_bus=OutputEventBus(ledger),
            )
        )
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        try:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            body = (
                await client.get(f"/api/threads/{tk}/history?include_panels=1")
            ).json()
            board_ids = {d["task_id"] for d in body["dispatch_tasks"]}
            assert board_ids == expected_open
            assert blocked_child.task_id not in board_ids
        finally:
            await client.aclose()
    finally:
        await storage.close()


async def test_rereport_need_decision_invalidates_stale_snapshot(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "rereport.db")
    ledger, store = storage.ledger, storage.store
    try:
        t = await _new_task(
            ledger, "feishu:dm:oc_rereport", "ev_rr", prompt="[NEED_DECISION]"
        )
        await ledger.mark_task_running(t.task_id)
        assert await ledger.record_report(
            t.task_id,
            ReportStatus.NEED_DECISION,
            "[NEED_DECISION] allow ls?",
            approval_scope=ApprovalScope.LARK_HIGH_RISK.value,
        )
        stale_snap = encode_waiting_approval(
            ApprovalBrief(
                scope=ApprovalScope.LARK_HIGH_RISK.value,
                detail="[NEED_DECISION] allow ls?",
            ),
            requested_at=utc_now(),
        )
        settled = await ledger.settle_delivered(
            t.task_id,
            "fm_rr_1",
            "[NEED_DECISION] allow ls?",
            waiting_approval_json=stale_snap,
        )
        assert settled.status == TaskStatus.NEED_DECISION
        assert settled.waiting_approval_json == stale_snap

        # Re-report with a broader scope + new question: old snapshot must
        # be dropped so the card brief never lags behind authorized scope.
        assert await ledger.record_report(
            t.task_id,
            ReportStatus.NEED_DECISION,
            "[NEED_DECISION] allow rm -rf build?",
            approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
        )
        updated = await ledger.get_task(t.task_id)
        assert updated is not None
        assert (
            updated.pending_approval_scope == ApprovalScope.GIT_HOST_PUSH.value
        )
        assert updated.waiting_approval_json == ""
        rebuilt = await build_approval_brief(updated, store)
        assert "allow ls?" not in rebuilt.detail
        assert "allow rm -rf build?" in rebuilt.detail
    finally:
        await storage.close()


async def test_native_approval_expiry_without_snapshot_expiry_uses_store(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "expiry_fallback.db")
    ledger, store = storage.ledger, storage.store
    try:
        t = await _new_task(ledger, "feishu:dm:oc_exp", "ev_exp")
        await ledger.mark_task_running(t.task_id)
        epoch, seq, _ = await store.attach_writer(t.session_id, force=True)
        past = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        req = ApprovalRequest(
            approval_id="appr_exp",
            origin_turn=1,
            origin_step=1,
            items=(
                ApprovalItem(
                    operation_id="op_exp",
                    call_id="call_exp",
                    name="bash",
                    canonical_arguments='{"command":"ls"}',
                    policy_version="1",
                    schema_version="1",
                ),
            ),
            expires_at=past,
        )
        await store.append(
            t.session_id, epoch, seq + 1, [approval_requested_event(req)]
        )
        # Bare set_task_status writes row-local fallback snapshot (no expiry).
        assert await ledger.set_task_status(t.task_id, TaskStatus.NEED_DECISION)
        latest = await ledger.get_task(t.task_id)
        assert latest is not None and latest.waiting_approval_json
        assert (
            native_approval_expired_from_snapshot(latest.waiting_approval_json)
            is None
        )
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        sched = NikaScheduler(deps)
        assert await sched._check_native_approval_expired(latest) is True

        # Naive ISO timestamps must not raise TypeError.
        naive_past = encode_waiting_approval(
            ApprovalBrief(expires_at="2000-01-01T00:00:00"),
            requested_at=utc_now(),
        )
        assert native_approval_expired_from_snapshot(naive_past) is True
    finally:
        await storage.close()


def test_turns_terminal_keeps_stopped_sync_pseudo_state() -> None:
    from tests.support import STATIC_URI, run_web_module

    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC_URI}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory([{ task_id: 'd_stop', kind: 'dispatch',\n"
        "  specialist: 'coder', status: 'running', prompt: 'run',\n"
        "  first_seq: 1, last_seq: 1 }], [{ kind: 'task_started',\n"
        "  task_id: 'd_stop', seq: 1, specialist: 'coder',\n"
        "  payload: { status: 'running', prompt: 'run' } }],\n"
        "  { preserveScroll: true, historicalOnly: false,\n"
        "    hasMoreTurns: false });\n"
        "feed.historicalOnly = false;\n"
        "feed.turns.get('d_stop').updateDispatch({ status: 'running' });\n"
        "feed.applyLifecycleSync({ state: 'stopped' }, 'd_stop', 'coder');\n"
        "const cur = feed.turns.get('d_stop').dispatchCard.state.status;\n"
        "feed.applyLifecycleSync({ state: 'done' }, 'd_stop', 'coder');\n"
        "const next = feed.turns.get('d_stop').dispatchCard.state.status;\n"
        "process.stdout.write(JSON.stringify({ cur, next }));\n"
    )
    assert out["cur"] == "stopped"
    assert out["next"] == "stopped"


async def test_comm_harness_collects_archived_need_decision_task(
    tmp_path: Path,
) -> None:
    from nika.eval.rsi.comm_harness import _collect_comm_artifacts

    storage = build_ledger_store(tmp_path / "arch_nd.db")
    ledger, store = storage.ledger, storage.store
    try:
        tk = "feishu:dm:oc_arch_nd"
        t = await _new_task(ledger, tk, "ev_arch_nd")
        await ledger.mark_task_running(t.task_id)
        await ledger.record_report(
            t.task_id, ReportStatus.NEED_DECISION, "[NEED_DECISION] approve?"
        )
        await ledger.settle_delivered(t.task_id, "fm_arch", "[NEED_DECISION]")
        assert await ledger.archive_thread(tk)
        waiting = await ledger.list_waiting_approval_tasks()
        assert [r.task_id for r in waiting] == [t.task_id]
        artifacts = await _collect_comm_artifacts(
            ledger, store, {"hard_mode": "1"}
        )
        assert artifacts.setup_meta is not None
        all_recs = json.loads(artifacts.setup_meta["comm_all_turns_json"])
        assert any(r["task_id"] == t.task_id for r in all_recs)
    finally:
        await storage.close()


async def test_purge_thread_also_deletes_delivery_outbox_rows(
    tmp_path: Path,
) -> None:
    """PR #99 R1 P2: physical thread purge removes delivery_outbox rows."""
    from datetime import UTC, datetime, timedelta

    from nika.skills.trace_tools import purge_eligible_threads

    storage = build_ledger_store(tmp_path / "purge_outbox.db")
    ledger, store = storage.ledger, storage.store
    try:
        tk = "web:purge_outbox_fsm"
        target = ReplyTarget(
            kind=ReplyKind.POCKET_CALLBACK,
            callback_url="https://pocket.example/cb",
            callback_token="tok",
        )
        dec = await ledger.accept_ingress(
            IngressEnvelope("ev_purge_ob", "feishu_dm", tk, "push", target)
        )
        t = dec.task
        assert t is not None
        await ledger.mark_task_running(t.task_id)
        await ledger.ensure_outbox_intent(
            thread_key=tk,
            task_id=t.task_id,
            kind="final",
            idempotency_key=f"pocket:{t.task_id}:fm1",
            reply_target=target,
            chunk_index=0,
            text="sensitive outbound body",
            alert_reason="done",
        )
        await ledger.settle_delivered(t.task_id, "fm1", "done")
        await ledger.archive_thread(tk)
        await ledger.mark_thread_dreamed(tk)
        old = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        ledger._conn.execute(
            "UPDATE threads SET updated_at = ?, archived_at = ? "
            "WHERE thread_key = ?",
            (old, old, tk),
        )
        ledger._conn.commit()
        purged = await purge_eligible_threads(ledger, store, retention_days=30)
        assert purged == [tk]
        left = ledger._conn.execute(
            "SELECT 1 FROM delivery_outbox WHERE thread_key = ?", (tk,)
        ).fetchall()
        assert left == []
    finally:
        await storage.close()
