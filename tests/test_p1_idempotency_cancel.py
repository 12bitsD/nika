"""P1 Slice 3: webhook/approval idempotency and parent-cancel cascade."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import FinishReason, ModelResponse

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import (
    FeishuAdapter,
    FeishuInboundEvent,
    RecordedFeishuTransport,
)
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import (
    SCHEMA_VERSION,
    ChildTaskSpec,
    TaskRecord,
)
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    make_minimal_packs,
    make_scheduler_deps,
    scheduler_stack,
)


@asynccontextmanager
async def _authed_client(deps: HttpDaemonDeps):
    app = create_http_app(deps)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    login = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", login.cookies["nika_session"])
    try:
        yield client
    finally:
        await client.aclose()


def test_schema_v15_columns_receipts_and_record_defaults(
    tmp_path: Path,
) -> None:
    rec = TaskRecord(
        task_id="t1",
        session_id="s1",
        thread_key="web:t",
        kind=TaskKind.INGRESS,
        specialist="main",
        depth=0,
        status=TaskStatus.QUEUED,
        prompt="hi",
        parent_task_id=None,
        origin_event_id="e1",
        origin_call_id="",
        report_status=None,
        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        summary="",
        final_message_id="",
        created_at="2026-12-12T00:00:00Z",
        updated_at="2026-12-12T00:00:00Z",
    )
    assert rec.stop_reason == ""
    assert rec.granted_approval_scope == ""

    db_file = tmp_path / "mig.db"
    conn = sqlite3.connect(db_file)
    conn.close()

    async def _run() -> None:
        ledger = NikaLedger(db_file)
        try:
            assert ledger._conn.execute("PRAGMA user_version").fetchone()[
                0
            ] == (SCHEMA_VERSION)
            assert SCHEMA_VERSION >= 20
            cols = {
                r[1] for r in ledger._conn.execute("PRAGMA table_info(tasks)")
            }
            assert "stop_reason" in cols
            assert "granted_approval_scope" in cols
            tables = {
                r[0]
                for r in ledger._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert "control_receipts" in tables
        finally:
            await ledger.close()

    asyncio.run(_run())


async def test_feishu_duplicate_webhook_and_slash_side_effects_once(
    tmp_path: Path,
) -> None:
    async with scheduler_stack(tmp_path) as st:
        feishu = FeishuAdapter(
            scheduler=st.sched,
            allowlist=frozenset({"ou_owner"}),
            transport=st.tx,
        )
        auth = SingleUserAuth.from_plaintext("pw")
        deps = HttpDaemonDeps(
            feishu_adapter=feishu,
            feishu_verification_token="fs_v_tok",
            auth=auth,
            ledger=st.ledger,
            scheduler=st.sched,
            event_bus=st.sched._deps.event_bus,
        )
        async with _authed_client(deps) as client:
            payload = {
                "header": {
                    "token": "fs_v_tok",
                    "event_id": "evt_fs_dup_1",
                    "event_type": "im.message.receive_v1",
                },
                "event": {
                    "sender": {"sender_id": {"open_id": "ou_owner"}},
                    "message": {
                        "message_id": "om_dup_1",
                        "chat_id": "oc_dup",
                        "content": json.dumps({"text": "hello dup"}),
                    },
                },
            }
            r1, r2 = await asyncio.gather(
                client.post("/webhooks/feishu", json=payload),
                client.post("/webhooks/feishu", json=payload),
            )
            assert r1.status_code == 200 and r2.status_code == 200
            await st.sched.drain()
            tasks = await st.ledger.list_tasks_for_thread("feishu:dm:oc_dup")
            assert len(tasks) == 1
            assert st.tx.final_card_texts == ["⏳ `main` thinking...", "ok"]

            slash = FeishuInboundEvent(
                actor_id="ou_owner",
                chat_id="oc_dup",
                chat_type="group",
                message_id="om_slash_1",
                text="/agent coder",
            )
            s1, s2 = await asyncio.gather(
                feishu.handle_event(slash),
                feishu.handle_event(slash),
            )
            assert s1 is True and s2 is True
            await st.sched.drain()
            assert (
                await st.ledger.get_focus_specialist("feishu:dm:oc_dup")
                == "coder"
            )
            agent_tasks = [
                t
                for t in await st.ledger.list_tasks_for_thread(
                    "feishu:dm:oc_dup"
                )
                if t.kind == TaskKind.INGRESS
            ]
            assert len(agent_tasks) == 1
            switch_replies = [
                text for _, _, text in st.tx.created_cards if "已切换到" in text
            ]
            assert len(switch_replies) == 1

            tk = "web:dup_client_req"
            w1, w2 = await asyncio.gather(
                client.post(
                    f"/api/threads/{tk}/messages",
                    json={"text": "web once", "client_request_id": "req-abc"},
                ),
                client.post(
                    f"/api/threads/{tk}/messages",
                    json={"text": "web once", "client_request_id": "req-abc"},
                ),
            )
            assert w1.status_code == 200 and w2.status_code == 200
            await st.sched.drain()
            web_tasks = await st.ledger.list_tasks_for_thread(tk)
            assert len(web_tasks) == 1


async def test_concurrent_approval_latch_and_reject_does_not_kill_sibling(
    tmp_path: Path,
) -> None:
    async with scheduler_stack(tmp_path) as st:
        tk = "web:approve_latch"
        await st.ledger.set_focus_specialist(tk, "main")
        await st.ledger.accept_ingress(
            IngressEnvelope(
                "ap1",
                "web",
                tk,
                "plan work",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        base = await st.ledger.get_active_task(tk)
        assert base is not None
        await st.ledger.mark_task_plan_pending(base.task_id, '{"goal":"g"}')

        feishu = FeishuAdapter(
            scheduler=st.sched, allowlist=frozenset({"ou_owner"})
        )
        deps = HttpDaemonDeps(
            feishu_adapter=feishu,
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=st.ledger,
            scheduler=st.sched,
            event_bus=st.sched._deps.event_bus,
        )
        async with _authed_client(deps) as client:
            card_payload = {
                "open_id": "ou_owner",
                "open_message_id": "om_card_1",
                "action": {
                    "value": {
                        "nika_action": "decide",
                        "thread_key": tk,
                        "decision": "approve",
                        "approval_id": base.task_id,
                    }
                },
                "header": {"event_id": "evt_card_approve_1"},
            }
            from nika.im.feishu_live import parse_lark_card_action

            web_req = client.post(
                f"/api/threads/{tk}/control",
                json={
                    "action": "decide",
                    "decision": "approve",
                    "approval_id": base.task_id,
                    "idempotency_key": "web-approve-1",
                },
            )

            async def _card() -> dict[str, Any]:
                act = parse_lark_card_action(card_payload)
                assert act is not None
                return await st.sched.apply_control(act)

            wr, cr = await asyncio.gather(web_req, _card())
            assert wr.status_code == 200
            assert cr["ok"] is True
            cont_id = wr.json().get("task_id") or cr.get("task_id")
            assert cont_id
            tasks = await st.ledger.list_tasks_for_thread(tk)
            continuations = [t for t in tasks if t.task_id != base.task_id]
            assert len(continuations) == 1
            cont = continuations[0]
            assert cont.origin_event_id == (
                f"decide:{tk}:{base.task_id}:{base.task_id}"
            )
            await st.sched.drain()
            settled_cont = await st.ledger.get_task(cont.task_id)
            assert settled_cont is not None
            assert settled_cont.status == TaskStatus.DONE
            assert settled_cont.granted_approval_scope == ""
            assert not st.runtime.has_approval(cont.session_id, "plan_approval")

        # Reject on a non-main approval must NOT stop a running sibling.
        coder_task = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=continuations[0].task_id,
                origin_event_id="ap_coder_ev",
                origin_call_id="ap_coder_call",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="need approval",
            )
        )
        await st.ledger.set_task_status(
            coder_task.task_id,
            TaskStatus.NEED_DECISION,
            approval_scope="git_host_push",
        )
        running_main = await st.ledger.accept_ingress(
            IngressEnvelope(
                "ap_main_new",
                "web",
                tk,
                "new main work",
                ReplyTarget(ReplyKind.WEB_ONLY),
                send_mode="queue",
            )
        )
        assert running_main.task is not None
        await st.ledger.mark_task_running(running_main.task.task_id)
        rej = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="feishu",
                actor_id="ou_owner",
                decision="reject",
                approval_id=coder_task.task_id,
            )
        )
        assert rej["ok"] is True
        coder_after = await st.ledger.get_task(coder_task.task_id)
        main_after = await st.ledger.get_task(running_main.task.task_id)
        assert coder_after is not None
        assert coder_after.status == TaskStatus.FAILED
        assert coder_after.stop_reason == "approval_reject"
        assert main_after is not None
        assert main_after.status == TaskStatus.RUNNING
        assert main_after.stop_reason == ""


async def test_approval_scope_survives_kill9_before_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "crash.db"
    storage = build_ledger_store(db_path)
    runtime = NikaToolRuntime()
    tx = RecordedFeishuTransport()
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), runtime, feishu_transport=tx
        )
    )
    spawned: list[str] = []
    monkeypatch.setattr(
        sched, "_spawn_runner", lambda t: spawned.append(t.task_id)
    )
    try:
        tk = "web:crash_approval"
        await storage.ledger.accept_ingress(
            IngressEnvelope(
                "cev1", "web", tk, "push", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        base = await storage.ledger.get_active_task(tk)
        assert base is not None
        await storage.ledger.set_task_status(
            base.task_id,
            TaskStatus.NEED_DECISION,
            approval_scope="git_host_push",
        )
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                decision="approve",
            )
        )
        assert res["ok"] is True
        cont = await storage.ledger.get_active_task(tk)
        assert cont is not None
        assert cont.granted_approval_scope == "git_host_push"
    finally:
        await sched.close()
        await storage.close()

    # Simulate kill -9: fresh process, empty approvals, queued resume.
    storage2 = build_ledger_store(db_path)
    runtime2 = NikaToolRuntime()
    observed: list[tuple[bool, bool]] = []

    class _GrantProbeProvider(StaticModelProvider):
        async def complete(self, request, *, attempt, cancel):
            observed.append(
                (
                    runtime2.has_approval(cont.session_id, "git_host_push"),  # type: ignore[union-attr]
                    runtime2.consume_approval(
                        cont.session_id,
                        "git_host_push",  # type: ignore[union-attr]
                    ),
                )
            )
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    sched2 = NikaScheduler(
        make_scheduler_deps(
            storage2, _GrantProbeProvider(), runtime2, feishu_transport=tx
        )
    )
    try:
        assert runtime2._approvals == {}
        await sched2.recover()
        await asyncio.wait_for(sched2.drain(), timeout=5)
        settled = await storage2.ledger.get_task(cont.task_id)
        assert settled is not None
        assert settled.status == TaskStatus.DONE
        assert settled.granted_approval_scope == ""
        # Grant was live DURING the resumed turn and consumable once.
        assert observed == [(True, True)]
        assert not runtime2.has_approval(settled.session_id, "git_host_push")
    finally:
        await sched2.close()
        await storage2.close()


async def test_retry_excludes_stopped_dedupes_and_resume_atomic(
    tmp_path: Path,
) -> None:
    async with scheduler_stack(tmp_path) as st:
        tk = "web:retry_resume"
        dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "rev1", "web", tk, "stopped", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec.task is not None
        await st.sched.stop(tk)
        assert await st.ledger.get_latest_failed_task(tk) is None
        r_stop = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.RETRY, thread_key=tk, source="web"
            )
        )
        assert r_stop["ok"] is False

        dec2 = await st.ledger.accept_ingress(
            IngressEnvelope(
                "rev2", "web", tk, "real fail", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec2.task is not None
        await st.ledger.set_task_status(dec2.task.task_id, TaskStatus.FAILED)
        r1, r2 = await asyncio.gather(
            st.sched.apply_control(
                ControlAction(
                    action=ControlActionKind.RETRY, thread_key=tk, source="web"
                )
            ),
            st.sched.apply_control(
                ControlAction(
                    action=ControlActionKind.RETRY, thread_key=tk, source="web"
                )
            ),
        )
        assert r1["ok"] is True and r2["ok"] is True
        assert r1["task_id"] == r2["task_id"]
        await st.sched.drain()
        all_tasks = await st.ledger.list_tasks_for_thread(tk)
        retries = [
            t
            for t in all_tasks
            if t.origin_event_id == f"retry:{dec2.task.task_id}"
        ]
        assert len(retries) == 1

        # Retry while another task is running must NOT steer into it.
        run_dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "rev3",
                "web",
                tk,
                "running now",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert run_dec.task is not None
        await st.ledger.mark_task_running(run_dec.task.task_id)
        r3 = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.RETRY, thread_key=tk, source="web"
            )
        )
        assert r3["ok"] is True
        still_running = await st.ledger.get_task(run_dec.task.task_id)
        assert still_running is not None
        assert still_running.prompt == "running now"

        # Atomic resume_interrupted.
        await st.ledger.set_task_status(
            still_running.task_id, TaskStatus.INTERRUPTED
        )
        tid1, tid2 = await asyncio.gather(
            st.sched.resume_interrupted(tk),
            st.sched.resume_interrupted(tk),
        )
        assert tid1 == tid2
        await st.sched.drain()
        final_tasks = await st.ledger.list_tasks_for_thread(tk)
        resumed = [t for t in final_tasks if "[从中断任务" in t.prompt]
        assert len(resumed) == 1


async def test_parent_cancel_cascades_grandchildren_and_shared_runner_safe(
    tmp_path: Path,
) -> None:
    gate_a = asyncio.Event()
    gate_b = asyncio.Event()
    started_a = asyncio.Event()
    started_b = asyncio.Event()

    class _GatedProvider(StaticModelProvider):
        async def complete(
            self, request: Any, *, attempt: int, cancel: Any
        ) -> ModelResponse:
            del attempt
            prompt = str(request.messages[-1].content or "")
            if "other_card" in prompt:
                started_b.set()
                return ModelResponse(
                    content="done other", finish_reason=FinishReason.STOP
                )
            started_a.set()
            await asyncio.wait_for(gate_a.wait(), timeout=3)
            if cancel.is_set():
                return ModelResponse(finish_reason=FinishReason.CANCELLED)
            return ModelResponse(
                content="done", finish_reason=FinishReason.STOP
            )

    storage = build_ledger_store(tmp_path / "cancel.db")
    runtime = NikaToolRuntime()
    deps = make_scheduler_deps(
        storage,
        _GatedProvider(),
        runtime,
        packs=make_minimal_packs(
            SpecialistId.MAIN, SpecialistId.CODER, SpecialistId.TOP_TALENT
        ),
    )
    sched = NikaScheduler(deps)
    try:
        tk_a = "web:card_a"
        p_dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "pa1", "web", tk_a, "parent", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert p_dec.task is not None
        await storage.ledger.mark_task_running(p_dec.task.task_id)
        child = await storage.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=p_dec.task.task_id,
                origin_event_id="pa1",
                origin_call_id="c1",
                thread_key=tk_a,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="child card_a",
            )
        )
        grand = await storage.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id="pa1",
                origin_call_id="g1",
                thread_key=tk_a,
                kind=TaskKind.CONSULT,
                specialist="top_talent",
                depth=1,
                prompt="grandchild",
            )
        )
        await storage.ledger.mark_task_running(grand.task_id)
        sched._runs.ensure_task(child)
        await asyncio.wait_for(started_a.wait(), timeout=3)

        # Other card task on the SAME coder specialist runner.
        pb = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "pb1",
                "web",
                "web:card_b",
                "parent b",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert pb.task is not None
        await storage.ledger.settle_delivered(pb.task.task_id, "fm_b", "ok")
        other = await storage.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=pb.task.task_id,
                origin_event_id="other_ev",
                origin_call_id="other_c",
                thread_key="web:card_b",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="other_card work",
            )
        )
        sched._runs.ensure_task(other)

        stopped = await sched.stop(tk_a)
        assert stopped is True
        for tid, expected_reason in (
            (p_dec.task.task_id, "user_stop"),
            (child.task_id, "user_stop"),
            (grand.task_id, "parent_cancel"),
        ):
            rec = await storage.ledger.get_task(tid)
            assert rec is not None
            assert rec.status == TaskStatus.FAILED
            assert rec.stop_reason == expected_reason, (tid, rec.stop_reason)

        await asyncio.wait_for(
            sched._runs.wait_settled(child.task_id), timeout=2
        )
        await asyncio.wait_for(
            sched._runs.wait_settled(p_dec.task.task_id), timeout=2
        )

        await asyncio.wait_for(started_b.wait(), timeout=3)
        await asyncio.wait_for(sched.drain(), timeout=3)
        other_done = await storage.ledger.get_task(other.task_id)
        assert other_done is not None
        assert other_done.status == TaskStatus.DONE
    finally:
        gate_a.set()
        gate_b.set()
        await sched.close()
        await storage.close()


async def test_late_writes_and_async_wake_suppressed_done_detached_survives(
    tmp_path: Path,
) -> None:
    async with scheduler_stack(tmp_path) as st:
        tk = "web:late_guard"
        dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "lev1",
                "feishu",
                tk,
                "stop me",
                ReplyTarget(ReplyKind.FEISHU_CARD, "oc_late"),
            )
        )
        assert dec.task is not None
        await st.ledger.mark_task_running(dec.task.task_id)
        await st.sched.stop(tk)

        # Late report / need_decision / deliver must not revive stopped task.
        rep_ok = await st.ledger.record_report(
            dec.task.task_id, ReportStatus.NEED_DECISION, "late"
        )
        assert rep_ok is False
        from nika.runtime.delivery import TaskDeliveryOwner

        latest = await st.ledger.get_task(dec.task.task_id)
        assert latest is not None
        cards_before = len(st.tx.action_card_states)
        owner = TaskDeliveryOwner(latest, st.sched._deps)
        from nextloop import FinalMessage

        await owner.deliver(
            FinalMessage(
                content="late final",
                final_message_id="fm_late",
                session_id=latest.session_id,
                turn=1,
                step=1,
            )
        )
        after_deliver = await st.ledger.get_task(dec.task.task_id)
        assert after_deliver is not None
        assert after_deliver.status == TaskStatus.FAILED
        assert after_deliver.stop_reason == "user_stop"
        finals = [
            s
            for s in st.tx.action_card_states[cards_before:]
            if s[2] == "final"
        ]
        assert finals == []

        # DONE parent detached child survives; stopped parent no wake.
        p_done = await st.ledger.accept_ingress(
            IngressEnvelope(
                "lev2",
                "web",
                tk,
                "parent done",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert p_done.task is not None
        await st.ledger.mark_task_running(p_done.task.task_id)
        await st.ledger.settle_delivered(p_done.task.task_id, "fm_done", "ok")
        det_ok = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=p_done.task.task_id,
                origin_event_id="lev2",
                origin_call_id="det1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="detached alive",
                async_wait=True,
            )
        )
        assert det_ok.async_wait is True
        assert await st.sched._is_orphaned_dispatch(det_ok) is False
        await st.sched.recover()
        assert (  # type: ignore[union-attr]
            await st.ledger.get_task(det_ok.task_id)
        ).status != TaskStatus.INTERRUPTED

        p_stop = await st.ledger.accept_ingress(
            IngressEnvelope(
                "lev3",
                "web",
                tk,
                "parent stop",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert p_stop.task is not None
        await st.ledger.mark_task_running(p_stop.task.task_id)
        det_stop = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=p_stop.task.task_id,
                origin_event_id="lev3",
                origin_call_id="det2",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="detached stopped",
                async_wait=True,
            )
        )
        await st.sched.stop(tk)
        assert (  # type: ignore[union-attr]
            await st.ledger.get_task(det_stop.task_id)
        ).status == TaskStatus.FAILED
        wakes_before = len(await st.ledger.list_tasks_for_thread(tk))
        p_stop_after = await st.ledger.get_task(p_stop.task.task_id)
        det_stop_after = await st.ledger.get_task(det_stop.task_id)
        assert p_stop_after is not None and det_stop_after is not None
        await st.sched._deliver_async_reply(
            p_stop_after, det_stop_after, "late reply"
        )
        wakes_after = [
            t
            for t in await st.ledger.list_tasks_for_thread(tk)
            if t.origin_event_id.startswith("peer_reply_")  # type: ignore[union-attr]
        ]
        assert len(wakes_after) == 0
        assert len(await st.ledger.list_tasks_for_thread(tk)) >= wakes_before


async def test_v14_to_v15_additive_migration_backfills_defaults(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "v14.db"
    ledger = NikaLedger(db_file)
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            "v14e1", "web", "web:v14", "legacy", ReplyTarget(ReplyKind.WEB_ONLY)
        )
    )
    assert dec.task is not None
    await ledger.close()

    raw = sqlite3.connect(db_file)
    raw.execute("ALTER TABLE tasks DROP COLUMN stop_reason")
    raw.execute("ALTER TABLE tasks DROP COLUMN granted_approval_scope")
    raw.execute("DROP TABLE control_receipts")
    raw.execute("PRAGMA user_version = 14")
    raw.commit()
    raw.close()

    reopened = NikaLedger(db_file)
    try:
        ver = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        task = await reopened.get_task(dec.task.task_id)
        assert task is not None
        assert task.stop_reason == ""
        assert task.granted_approval_scope == ""
        assert reopened._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='control_receipts'"
        ).fetchone()
    finally:
        await reopened.close()


async def test_cancel_peer_task_cascades_and_late_status_writes_blocked(
    tmp_path: Path,
) -> None:
    async with scheduler_stack(tmp_path) as st:
        tk = "web:cancel_peer"
        parent = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="cp1",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="parent",
            )
        )
        await st.ledger.mark_task_running(parent.task_id)
        child = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="cp1",
                origin_call_id="c1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="child",
            )
        )
        await st.ledger.mark_task_running(child.task_id)
        grand = await st.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id="cp1",
                origin_call_id="g1",
                thread_key=tk,
                kind=TaskKind.CONSULT,
                specialist="top_talent",
                depth=1,
                prompt="grand",
            )
        )
        await st.ledger.mark_task_running(grand.task_id)

        msg = await st.sched._cancel_peer_task(tk, child.task_id)
        assert "ok=True" in msg
        assert (await st.ledger.get_task(parent.task_id)).status == (  # type: ignore[union-attr]
            TaskStatus.RUNNING
        )
        for tid in (child.task_id, grand.task_id):
            rec = await st.ledger.get_task(tid)
            assert rec is not None
            assert rec.status == TaskStatus.FAILED
            assert rec.stop_reason == "parent_cancel"

        # Stop parent, then try every late write path.
        await st.sched.stop(tk)
        assert not await st.ledger.set_task_status(
            parent.task_id,
            TaskStatus.NEED_DECISION,
            approval_scope="git_host_push",
        )
        assert not await st.ledger.mark_task_plan_pending(
            parent.task_id, '{"goal":"late"}'
        )
        await st.sched._runs._run_one(parent, [])
        final = await st.ledger.get_task(parent.task_id)
        assert final is not None
        assert final.status == TaskStatus.FAILED
        assert final.stop_reason == "user_stop"


async def test_detached_done_parent_wakes_and_client_request_id_validated(
    tmp_path: Path,
) -> None:
    async with scheduler_stack(tmp_path) as st:
        tk = "web:detached_wake"
        p_dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "dw1", "web", tk, "parent", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert p_dec.task is not None
        await st.ledger.mark_task_running(p_dec.task.task_id)
        child = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=p_dec.task.task_id,
                origin_event_id="dw1",
                origin_call_id="dc1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=1,
                prompt="detached",
                async_wait=True,
            )
        )
        await st.ledger.settle_delivered(p_dec.task.task_id, "fm_p", "done")
        await st.ledger.mark_task_running(child.task_id)
        await st.ledger.settle_delivered(child.task_id, "fm_c", "child done")
        child_done = await st.ledger.get_task(child.task_id)
        parent_done = await st.ledger.get_task(p_dec.task.task_id)
        assert child_done is not None and parent_done is not None
        await st.sched._deliver_async_reply(
            parent_done, child_done, "peer result"
        )
        wakes = [
            t
            for t in await st.ledger.list_tasks_for_thread(tk)
            if t.origin_call_id == f"peer_reply_{child.task_id}"
        ]
        assert len(wakes) == 1
        await st.sched.drain()

        feishu = FeishuAdapter(
            scheduler=st.sched, allowlist=frozenset({"ou_owner"})
        )
        deps = HttpDaemonDeps(
            feishu_adapter=feishu,
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=st.ledger,
            scheduler=st.sched,
        )
        async with _authed_client(deps) as client:
            bad = await client.post(
                f"/api/threads/{tk}/messages",
                json={"text": "x", "client_request_id": "a" * 256},
            )
            assert bad.status_code == 400
            assert bad.json()["error"] == "invalid_client_request_id"


async def test_concurrent_image_webhook_and_ws_hydrate_once(
    tmp_path: Path,
) -> None:
    from nika.core.attachments import AttachmentStore
    from nika.daemon.assembly import _build_feishu_ws_bridge
    from nika.im.feishu_live import FeishuAppCredentials

    fetch_calls = 0

    class _CountingTransport(RecordedFeishuTransport):
        async def fetch_resource(
            self, message_id: str, file_key: str, resource_type: str = "file"
        ) -> tuple[bytes, str, str]:
            nonlocal fetch_calls
            fetch_calls += 1
            await asyncio.sleep(0.02)
            return b"png-bytes", f"{file_key}.png", "image/png"

    async with scheduler_stack(tmp_path, tx=_CountingTransport()) as st:
        feishu = FeishuAdapter(
            scheduler=st.sched,
            allowlist=frozenset({"ou_owner"}),
            transport=st.tx,
        )
        deps = HttpDaemonDeps(
            feishu_adapter=feishu,
            feishu_transport=st.tx,
            attachments=AttachmentStore(tmp_path / "http_atts"),
            feishu_verification_token="fs_v_tok",
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=st.ledger,
            scheduler=st.sched,
            event_bus=st.sched._deps.event_bus,
        )
        img_payload = {
            "header": {
                "token": "fs_v_tok",
                "event_id": "evt_img_race",
                "event_type": "im.message.receive_v1",
            },
            "event": {
                "sender": {"sender_id": {"open_id": "ou_owner"}},
                "message": {
                    "message_id": "om_img_race",
                    "chat_id": "oc_img",
                    "message_type": "image",
                    "content": json.dumps({"image_key": "img_key_1"}),
                },
            },
        }
        async with _authed_client(deps) as client:
            r1, r2 = await asyncio.gather(
                client.post("/webhooks/feishu", json=img_payload),
                client.post("/webhooks/feishu", json=img_payload),
            )
            assert r1.status_code == 200 and r2.status_code == 200
            await st.sched.drain()
            assert fetch_calls == 1
            assert (
                len(await st.ledger.list_tasks_for_thread("feishu:dm:oc_img"))
                == 1
            )

        creds = FeishuAppCredentials(
            app_id="cli_app", app_secret="sec", owner_open_id="ou_owner"
        )
        bridge = _build_feishu_ws_bridge(
            credentials=creds,
            scheduler=st.sched,
            transport=st.tx,  # type: ignore[arg-type]
            attachments=AttachmentStore(tmp_path / "ws_atts"),
            allowlist=frozenset({"ou_owner"}),
            asr=None,
            burst_window_ms=0,
        )
        ws_frame = {
            "event": {
                "sender": {"sender_id": {"open_id": "ou_owner"}},
                "message": {
                    "message_id": "om_ws_img_race",
                    "chat_id": "oc_ws_img",
                    "message_type": "image",
                    "content": json.dumps({"image_key": "img_key_2"}),
                },
            }
        }
        before = fetch_calls
        await asyncio.gather(
            bridge._on_message(ws_frame),
            bridge._on_message(ws_frame),
        )
        await st.sched.drain()
        assert fetch_calls - before == 1
        assert (
            len(await st.ledger.list_tasks_for_thread("feishu:dm:oc_ws_img"))
            == 1
        )


async def test_burst_merge_preserves_all_mids_against_replay(
    tmp_path: Path,
) -> None:
    from nika.im.feishu_burst import FeishuBurstBatcher

    async with scheduler_stack(tmp_path) as st:
        feishu = FeishuAdapter(
            scheduler=st.sched,
            allowlist=frozenset({"ou_owner"}),
            transport=st.tx,
        )

        async def _claim(mid: str) -> bool:
            return await st.ledger.try_claim_ingress_event(
                f"feishu:{mid}", source="feishu", thread_key="feishu:pending"
            )

        async def _handle(ev: FeishuInboundEvent) -> bool:
            return await feishu.handle_event(ev, preclaimed=True)

        batcher = FeishuBurstBatcher(
            _handle,
            window_ms=60,
            has_event=lambda mid: st.ledger.has_ingress_event(f"feishu:{mid}"),
            claim_event=_claim,
        )
        ev1 = FeishuInboundEvent(
            message_id="om_1", actor_id="ou_owner", chat_id="oc_b", text="hello"
        )
        ev2 = FeishuInboundEvent(
            message_id="om_2", actor_id="ou_owner", chat_id="oc_b", text="world"
        )
        await batcher.submit(ev1, preclaimed=True)
        await batcher.submit(ev2, preclaimed=True)
        # Replay om_1 inside the merge window must be dropped.
        await batcher.submit(ev1, preclaimed=True)
        await batcher.close()
        await st.sched.drain()
        tasks = await st.ledger.list_tasks_for_thread("feishu:dm:oc_b")
        assert len(tasks) == 1
        assert "hello" in tasks[0].prompt and "world" in tasks[0].prompt
        assert tasks[0].prompt.count("hello") == 1
        assert await st.ledger.has_ingress_event("feishu:om_1")
        assert await st.ledger.has_ingress_event("feishu:om_2")

        # Replay om_1 after flush must also be dropped (no second task).
        await batcher.submit(ev1)
        await batcher.close()
        await st.sched.drain()
        assert len(await st.ledger.list_tasks_for_thread("feishu:dm:oc_b")) == 1

        # A genuinely new message still goes through.
        ev3 = FeishuInboundEvent(
            message_id="om_3", actor_id="ou_owner", chat_id="oc_b", text="next"
        )
        await batcher.submit(ev3)
        await batcher.close()
        await st.sched.drain()
        assert len(await st.ledger.list_tasks_for_thread("feishu:dm:oc_b")) == 2


async def test_plan_approve_atomic_untaint_and_stop_leaves_no_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scheduler_stack(tmp_path) as st:
        tk = "web:plan_atomic"
        await st.ledger.set_thread_execution_mode(tk, "plan")
        dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "plan_ev1",
                "web",
                tk,
                "make plan",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await st.sched.drain()
        assert await st.ledger.mark_task_plan_pending(
            dec.task.task_id, json.dumps({"summary": "s", "steps": []})
        )
        sid = dec.task.session_id
        spawned: list[TaskRecord] = []
        monkeypatch.setattr(st.sched, "_spawn_runner", spawned.append)
        res = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                decision="approve",
            )
        )
        assert res["ok"] is True
        cont_id = str(res["task_id"])
        cont = await st.ledger.get_task(cont_id)
        assert cont is not None
        assert cont.plan_taint is False
        th = await st.ledger.get_thread(tk)
        assert th is not None and th.execution_mode == "normal"
        # Simulate crash right after decide_approval_task commits: DB alone
        # must already show normal mode + untainted continuation + no taint.
        row = st.ledger._conn.execute(
            "SELECT execution_mode FROM threads WHERE thread_key = ?", (tk,)
        ).fetchone()
        assert row is not None and row["execution_mode"] == "normal"
        taint_row = st.ledger._conn.execute(
            "SELECT plan_taint, granted_approval_scope FROM tasks "
            "WHERE task_id = ?",
            (cont_id,),
        ).fetchone()
        assert taint_row is not None and taint_row["plan_taint"] == 0
        assert taint_row["granted_approval_scope"] == "plan_approval"
        # Approving grants once in memory; stopping before the runner
        # claims the task must revoke that unconsumed grant.
        assert len(spawned) == 1
        assert st.runtime.has_approval(sid, "plan_approval")
        await st.sched.stop(tk)
        await st.sched.drain()
        assert not st.runtime.has_approval(sid, "plan_approval")
        cancelled = await st.ledger.get_task(cont_id)
        assert cancelled is not None
        assert cancelled.status == TaskStatus.FAILED
        assert cancelled.granted_approval_scope == ""


async def test_recover_reaps_unfinalized_preclaims(tmp_path: Path) -> None:
    db_path = tmp_path / "reap.db"
    storage = build_ledger_store(db_path)
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider(), NikaToolRuntime())
    )
    try:
        await storage.ledger.accept_ingress(
            IngressEnvelope(
                "feishu:om_done",
                "feishu",
                "feishu:dm:oc_r",
                "done msg",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert await storage.ledger.try_claim_ingress_event(
            "feishu:om_inflight", source="feishu", thread_key="feishu:pending"
        )
    finally:
        await sched.close()
        await storage.close()

    storage2 = build_ledger_store(db_path)
    sched2 = NikaScheduler(
        make_scheduler_deps(storage2, StaticModelProvider(), NikaToolRuntime())
    )
    try:
        await sched2.recover_offline()
        assert not await storage2.ledger.has_ingress_event("feishu:om_inflight")
        assert await storage2.ledger.has_ingress_event("feishu:om_done")
    finally:
        await sched2.close()
        await storage2.close()


async def test_unconsumed_grant_never_leaks_after_done_or_stop_mid_run(
    tmp_path: Path,
) -> None:
    gate = asyncio.Event()

    class _HoldProvider(StaticModelProvider):
        async def complete(self, request, *, attempt, cancel):
            await gate.wait()
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    async with scheduler_stack(tmp_path) as st:
        tk = "web:grant_leak"
        dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "gl_1", "web", tk, "q1", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec.task is not None
        await st.sched.drain()
        await st.ledger.record_report(
            dec.task.task_id,
            ReportStatus.NEED_DECISION,
            "[NEED_DECISION] git_host_push requires approval",
            approval_scope="git_host_push",
        )
        await st.ledger.set_task_status(
            dec.task.task_id, TaskStatus.NEED_DECISION
        )
        sid = dec.task.session_id
        # Case 1: turn finishes WITHOUT calling the gated tool.
        res = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                decision="approve",
                approval_id=dec.task.task_id,
            )
        )
        assert res["ok"] is True
        await st.sched.drain()
        assert not st.runtime.has_approval(sid, "git_host_push")

        # Case 2: turn is running (not yet at tool) when user stops.
        dec2 = await st.ledger.accept_ingress(
            IngressEnvelope(
                "gl_2", "web", tk, "q2", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec2.task is not None
        await st.sched.drain()
        await st.ledger.record_report(
            dec2.task.task_id,
            ReportStatus.NEED_DECISION,
            "[NEED_DECISION] git_host_push requires approval",
            approval_scope="git_host_push",
        )
        await st.ledger.set_task_status(
            dec2.task.task_id, TaskStatus.NEED_DECISION
        )
        hold = _HoldProvider()
        st.sched._deps.provider = hold
        st.sched._deps.provider_resolver = lambda _spec: hold
        res2 = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                decision="approve",
                approval_id=dec2.task.task_id,
            )
        )
        assert res2["ok"] is True
        cont = await st.ledger.get_task(str(res2["task_id"]))
        assert cont is not None
        for _ in range(50):
            cur = await st.ledger.get_task(cont.task_id)
            if cur is not None and cur.status == TaskStatus.RUNNING:
                break
            await asyncio.sleep(0.01)
        assert st.runtime.has_approval(sid, "git_host_push")
        await st.sched.stop(tk)
        gate.set()
        await st.sched.drain()
        assert not st.runtime.has_approval(sid, "git_host_push")


async def test_cancel_queued_task_does_not_cancel_running_same_session(
    tmp_path: Path,
) -> None:
    async with scheduler_stack(tmp_path) as st:
        sid = "sess_shared_test"
        tk = "web:same_sid"
        d1 = await st.ledger.accept_ingress(
            IngressEnvelope(
                "ss_1", "web", tk, "t1", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert d1.task is not None
        # Place a fake executing entry for task A on sid, and cancel queued B.
        gate = asyncio.Event()
        cancelled = False

        class _LoopSpy:
            async def cancel(self, target_sid: str, reason: str) -> bool:
                nonlocal cancelled
                if target_sid == sid:
                    cancelled = True
                return True

        rq = st.sched._runs
        rq._loop = _LoopSpy()  # type: ignore[assignment]

        async def _pending() -> None:
            await gate.wait()

        exec_task = asyncio.create_task(_pending())
        rq._executing[d1.task.task_id] = (sid, exec_task)
        # Cancelling a DIFFERENT queued task_id on the same session must not
        # cancel the running session loop.
        await rq.cancel_task("task_other_queued", session_id=sid)
        assert cancelled is False
        assert not exec_task.cancelled()
        # Cancelling the actual executing task does cancel its loop.
        await rq.cancel_task(d1.task.task_id, session_id=sid)
        assert cancelled is True
        gate.set()
        await asyncio.gather(exec_task, return_exceptions=True)


async def test_card_cancel_dedupes_rows_and_async_wake_stop_race(
    tmp_path: Path,
) -> None:
    async with scheduler_stack(tmp_path) as st:
        tk = "web:cte_dedup"
        parent_dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "cte_p", "web", tk, "parent", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert parent_dec.task is not None
        parent = parent_dec.task
        child = await st.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="cte_p",
                origin_call_id="peer_reply_x",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="main",
                depth=0,
                prompt="wake",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        # Seed two uses on parent and grant in runtime.
        await st.ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET granted_approval_scope = 'git_host_push' "
                "WHERE task_id = ?",
                (parent.task_id,),
            )
        )
        st.runtime.grant_approval(parent.session_id, "git_host_push", uses=2)
        cancelled = await st.ledger.cancel_open_card_tasks_detailed(tk)
        ids = [t.task_id for t in cancelled]
        assert len(ids) == len(set(ids)) == 2
        # Simulate stop: revoking once per unique cancelled task leaves 1 use.
        for t in cancelled:
            if t.granted_approval_scope:
                st.runtime.revoke_approval(
                    t.session_id, t.granted_approval_scope
                )
        assert st.runtime._approvals.get(parent.session_id) == {
            "git_host_push": 1
        }
        assert child.task_id in ids

        # Atomic wake guard refuses to insert peer_reply_ after stop.
        blocked_wake = await st.ledger.create_card_agent_task_unstopped(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id="cte_p",
                origin_call_id="peer_reply_late",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="main",
                depth=0,
                prompt="late wake",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert blocked_wake is None


async def test_card_actions_scoped_by_nonce_and_action_never_share_receipt(
    tmp_path: Path,
) -> None:
    """PR #94 R1 P1: card message_id must never alias distinct actions."""
    from nika.im.feishu import build_cardkit2_payload
    from nika.im.feishu_live import (
        _normalize_lark_cli_card_action,
        parse_lark_card_action,
    )

    tk = "feishu:dm:oc_card_scope"
    c1 = build_cardkit2_payload("work", thread_key=tk, state="running")
    c2 = build_cardkit2_payload("work", thread_key=tk, state="running")
    v1 = c1["body"]["elements"][-1]["columns"][0]["elements"][0]["behaviors"][
        0
    ]["value"]
    v2 = c2["body"]["elements"][-1]["columns"][0]["elements"][0]["behaviors"][
        0
    ]["value"]
    assert v1["action_id"] and v1["action_id"] != v2["action_id"]

    # Legacy callbacks without action_id/event_id must not use card mid.
    legacy = parse_lark_card_action(
        {
            "open_message_id": "om_same_card",
            "operator": {"open_id": "ou_owner"},
            "action": {"value": {"action": "stop", "thread_key": tk}},
        }
    )
    assert legacy is not None and legacy.event_id == ""
    cli = parse_lark_card_action(
        _normalize_lark_cli_card_action(
            {  # type: ignore[arg-type]
                "operator_id": "ou_owner",
                "message_id": "om_same_card",
                "action_value": json.dumps(
                    {"action": "stop", "thread_key": tk}
                ),
            }
        )
    )
    assert cli is not None and cli.event_id == ""
    with_action = parse_lark_card_action(
        {
            "event": {
                "message_id": "om_same_card",
                "operator": {"open_id": "ou_owner"},
                "action": {"value": v1},
            }
        }
    )
    assert with_action is not None
    assert with_action.event_id == v1["action_id"]

    async with scheduler_stack(tmp_path) as st:
        stop_res = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.STOP,
                thread_key=tk,
                source="feishu_card",
                event_id="shared_key",
            )
        )
        assert stop_res["ok"] is False  # idle card: no receipt written
        dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "cs_1",
                "feishu_dm",
                tk,
                "hold",
                ReplyTarget(ReplyKind.FEISHU_CARD, "oc_card_scope"),
            )
        )
        assert dec.task is not None
        await st.ledger.mark_task_running(dec.task.task_id)
        stopped = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.STOP,
                thread_key=tk,
                source="feishu_card",
                event_id="shared_key",
            )
        )
        assert stopped["ok"] is True
        # Same event_id on another action or another thread must not replay.
        retry_res = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.RETRY,
                thread_key=tk,
                source="feishu_card",
                event_id="shared_key",
            )
        )
        assert retry_res.get("action") == "retry"
        assert not retry_res.get("duplicate")
        other_stop = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.STOP,
                thread_key="feishu:dm:oc_other",
                source="feishu_card",
                event_id="shared_key",
            )
        )
        assert other_stop.get("action") == "stop"
        assert not other_stop.get("duplicate")
        await st.sched.stop(tk)
        await st.sched.drain()


async def test_queue_delete_and_steer_rollback_handle_queued_grant(
    tmp_path: Path,
) -> None:
    """PR #94 R1 P1: queue_delete revokes queued grant; steer miss restores."""
    async with scheduler_stack(tmp_path) as st:
        tk = "web:qdel_grant"
        dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "qd_1", "web", tk, "need push", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec.task is not None
        await st.sched.drain()
        sid = dec.task.session_id
        await st.ledger.record_report(
            dec.task.task_id,
            ReportStatus.NEED_DECISION,
            "[NEED_DECISION] push",
            approval_scope="git_host_push",
        )
        await st.ledger.set_task_status(
            dec.task.task_id, TaskStatus.NEED_DECISION
        )
        hold = await st.ledger.accept_ingress(
            IngressEnvelope(
                "qd_hold",
                "web",
                tk,
                "hold",
                ReplyTarget(ReplyKind.WEB_ONLY),
                send_mode="queue",
            )
        )
        assert hold.task is not None
        await st.ledger.mark_task_running(hold.task.task_id)

        approved = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                decision="approve",
                approval_id=dec.task.task_id,
            )
        )
        cont_id = str(approved["task_id"])
        assert st.runtime.has_approval(sid, "git_host_push")

        # Steer-miss rollback must restore granted_approval_scope in DB.
        from nika.contracts import QUEUE_STEERED_MARKER

        claimed = await st.ledger.supersede_queued_ingress(
            cont_id,
            thread_key=tk,
            specialist="main",
            marker=QUEUE_STEERED_MARKER,
        )
        assert claimed is not None
        assert claimed.granted_approval_scope == "git_host_push"
        restored = await st.ledger.restore_queued_ingress(
            cont_id,
            thread_key=tk,
            specialist="main",
            marker=QUEUE_STEERED_MARKER,
            granted_approval_scope=claimed.granted_approval_scope,
        )
        assert restored is not None
        assert restored.granted_approval_scope == "git_host_push"

        deleted = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.QUEUE_DELETE,
                thread_key=tk,
                source="web",
                target=cont_id,
            )
        )
        assert deleted["ok"] is True
        after = await st.ledger.get_task(cont_id)
        assert after is not None and after.granted_approval_scope == ""
        assert not st.runtime.has_approval(sid, "git_host_push")
        await st.sched.stop(tk)
        await st.sched.drain()


async def test_doc_comment_multiple_replies_have_independent_idempotency(
    tmp_path: Path,
) -> None:
    """PR #94 R1 P1: replies on one doc comment are distinct; replay dedupes."""
    async with scheduler_stack(tmp_path) as st:
        feishu = FeishuAdapter(
            scheduler=st.sched,
            allowlist=frozenset({"ou_owner"}),
            transport=st.tx,
        )
        auth = SingleUserAuth.from_plaintext("pw")
        deps = HttpDaemonDeps(
            feishu_adapter=feishu,
            feishu_verification_token="fs_v_tok",
            auth=auth,
            ledger=st.ledger,
            scheduler=st.sched,
            event_bus=st.sched._deps.event_bus,
        )
        async with _authed_client(deps) as client:

            def _reply(evt: str, mid: str, text: str) -> dict[str, Any]:
                return {
                    "header": {"token": "fs_v_tok", "event_id": evt},
                    "event": {
                        "comment_id": "cmt_shared",
                        "message_id": mid,
                        "doc_token": "doc_tok_1",
                        "actor_id": "ou_owner",
                        "text": text,
                    },
                }

            p1 = _reply("evt_r1", "om_reply_1", "first reply")
            p2 = _reply("evt_r2", "om_reply_2", "second reply")
            r1 = await client.post("/webhooks/feishu", json=p1)
            r2 = await client.post("/webhooks/feishu", json=p2)
            dup1 = await client.post("/webhooks/feishu", json=p1)
            dup2 = await client.post("/webhooks/feishu", json=p2)
            assert r1.status_code == 200 and r1.json()["accepted"] is True
            assert r2.status_code == 200 and r2.json()["accepted"] is True
            assert not r2.json().get("duplicate")
            assert dup1.status_code == 200 and dup1.json()["duplicate"] is True
            assert dup2.status_code == 200 and dup2.json()["duplicate"] is True
            await st.sched.drain()
            tasks = await st.ledger.list_tasks_for_thread(
                "feishu:comment:doc_tok_1:cmt_shared"
            )
            prompts = [t.prompt for t in tasks if t.kind == TaskKind.INGRESS]
            assert sum("first reply" in p for p in prompts) == 1
            assert await st.ledger.has_ingress_event("feishu:om_reply_1")
            assert await st.ledger.has_ingress_event("feishu:om_reply_2")


async def test_consumed_task_grant_not_revoked_on_stop_or_close(
    tmp_path: Path,
) -> None:
    """PR #94 R1 P2: stop/close only revokes unconsumed task grants."""
    async with scheduler_stack(tmp_path) as st:
        tk = "web:grant_consumed"
        dec = await st.ledger.accept_ingress(
            IngressEnvelope(
                "gc_1", "web", tk, "push", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec.task is not None
        await st.sched.drain()
        sid = dec.task.session_id
        await st.ledger.record_report(
            dec.task.task_id,
            ReportStatus.NEED_DECISION,
            "[NEED_DECISION] push",
            approval_scope="git_host_push",
        )
        await st.ledger.set_task_status(
            dec.task.task_id, TaskStatus.NEED_DECISION
        )
        approved = await st.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                decision="approve",
                approval_id=dec.task.task_id,
            )
        )
        cont_id = str(approved["task_id"])
        await st.ledger.mark_task_running(cont_id)
        assert st.runtime.consume_approval(sid, "git_host_push") is True
        assert not st.runtime.has_approval(sid, "git_host_push")

        # A fresh grant arrives on the same session before close/stop.
        st.runtime.grant_approval(sid, "git_host_push", uses=1)
        leftover = await st.ledger.consume_task_grant_on_close(cont_id)
        assert leftover == "git_host_push"
        st.runtime.revoke_task_grant(sid, leftover)
        assert st.runtime.has_approval(sid, "git_host_push")
        await st.sched.stop(tk)
        assert st.runtime.has_approval(sid, "git_host_push")
        await st.sched.drain()
        settled = await st.ledger.get_task(cont_id)
        assert settled is not None and settled.status == TaskStatus.FAILED
