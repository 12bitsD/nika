"""Issue #24: explicit steer/queue routing, CAS mutations, and /queue API."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelResponse,
)

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.attachments import AttachmentStore
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.runtime.feishu_commands import handle_feishu_slash_command
from nika.runtime.scheduler import NikaScheduler
from nika.storage.ledger_records import ChildTaskSpec
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import LedgerStore, build_ledger_store, make_scheduler_deps


def _env(
    event_id: str,
    prompt: str,
    *,
    tk: str = "web:q24",
    mode: str = "auto",
    specialist: str | None = None,
) -> IngressEnvelope:
    return IngressEnvelope(
        event_id=event_id,
        source=IngressSource.WEB,
        thread_key=tk,
        prompt=prompt,
        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        requested_specialist=specialist,
        send_mode=mode,
    )


class _GateProvider:
    """Holds the first turn open until released, then answers FIFO turns."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.first_started = asyncio.Event()
        self.seen_users: list[list[str]] = []
        self.turn_count = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        users = [
            str(m.content or "")
            for m in request.messages
            if m.role == "user"
        ]
        self.seen_users.append(users)
        if self.turn_count == 0:
            self.turn_count += 1
            self.first_started.set()
            await self.gate.wait()
        return ModelResponse(content="ok", finish_reason=FinishReason.STOP)


async def test_explicit_queue_never_steers_and_keeps_active_task_on_t1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = build_ledger_store(tmp_path / "q24.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    steer_calls: list[str] = []
    real_steer = sched._loop.steer

    async def _spy_steer(
        session_id: str, content: str, *, input_id: str | None = None
    ) -> bool:
        steer_calls.append(content)
        return await real_steer(session_id, content, input_id=input_id)

    monkeypatch.setattr(sched._loop, "steer", _spy_steer)
    try:
        t1_id = await sched.ingest(_env("ev_t1", "T1_ORIGINAL"))
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        thread0 = await storage.ledger.get_thread("web:q24")
        assert thread0 is not None and thread0.active_task_id == t1_id

        out_q1 = await sched.ingest_with_outcome(
            _env("ev_q1", "Q1_QUEUED", mode="queue")
        )
        out_q2 = await sched.ingest_with_outcome(
            _env("ev_q2", "Q2_QUEUED", mode="queue")
        )
        assert out_q1.queued is True and out_q1.steered is False
        assert out_q2.queued is True and out_q2.steered is False
        assert steer_calls == []
        flat_seen = "\n".join(u for turn in provider.seen_users for u in turn)
        assert "Q1_QUEUED" not in flat_seen and "Q2_QUEUED" not in flat_seen

        # Landmine 1: active_task_id must STILL point to running T1.
        thread1 = await storage.ledger.get_thread("web:q24")
        assert thread1 is not None and thread1.active_task_id == t1_id

        out_s1 = await sched.ingest_with_outcome(
            _env("ev_s1", "S1_STEER", mode="steer")
        )
        assert out_s1.task_id == t1_id and out_s1.steered is True
        ctl = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.STEER,
                thread_key="web:q24",
                source="web",
                text="CONTROL_STEER",
            )
        )
        assert ctl["ok"] is True and ctl["task_id"] == t1_id
        assert any("S1_STEER" in c for c in steer_calls)
        assert any("CONTROL_STEER" in c for c in steer_calls)
        assert not any("Q1_QUEUED" in c for c in steer_calls)

        queued_rows = await storage.ledger.list_thread_queue("web:q24", "main")
        assert [r.prompt for r in queued_rows] == ["Q1_QUEUED", "Q2_QUEUED"]

        provider.gate.set()
        await sched.drain()
        last_user_per_turn = [
            next((u for u in reversed(turn) if u.strip()), "")
            for turn in provider.seen_users
        ]
        q1_idx = next(
            i for i, u in enumerate(last_user_per_turn) if "Q1_QUEUED" in u
        )
        q2_idx = next(
            i for i, u in enumerate(last_user_per_turn) if "Q2_QUEUED" in u
        )
        assert 0 < q1_idx < q2_idx

        # Idle send_mode='queue' starts immediately (not parked).
        idle_out = await sched.ingest_with_outcome(
            _env("ev_idle_q", "IDLE_QUEUE_MODE", tk="web:idle24", mode="queue")
        )
        assert idle_out.queued is False
        await sched.drain()
        idle_task = await storage.ledger.get_task(idle_out.task_id)
        assert idle_task is not None and idle_task.status == TaskStatus.DONE
    finally:
        await sched.close()
        await storage.close()


def test_invalid_send_mode_rejected() -> None:
    with pytest.raises(ValueError, match="send_mode"):
        _env("ev_bad", "x", mode="bogus")


async def _one_race_round(
    sched: NikaScheduler,
    storage: LedgerStore,
    idx: int,
    loop_runs: list[str],
) -> None:
    tk = f"web:race:{idx}"
    barrier = asyncio.Barrier(2)
    t1 = await storage.ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id=f"ev_t1_{idx}",
            origin_call_id=None,
            thread_key=tk,
            kind=TaskKind.INGRESS,
            specialist=SpecialistId.MAIN,
            depth=0,
            prompt=f"T1_{idx}",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    await storage.ledger.mark_task_running(t1.task_id)
    q = await storage.ledger.accept_ingress(
        _env(f"ev_q_{idx}", f"Q_{idx}", tk=tk, mode="queue")
    )
    assert q.task is not None
    qid = q.task.task_id
    op_kind = (
        ControlActionKind.QUEUE_EDIT,
        ControlActionKind.QUEUE_DELETE,
        ControlActionKind.QUEUE_STEER,
    )[idx % 3]
    real_mark = storage.ledger.mark_task_running

    async def _runner_claim() -> bool:
        await storage.ledger.set_task_status(t1.task_id, TaskStatus.DONE)
        await barrier.wait()
        claimed = await real_mark(qid)
        if claimed:
            after = await storage.ledger.get_task(qid)
            if after is not None:
                loop_runs.append(after.prompt)
                await storage.ledger.set_task_status(qid, TaskStatus.DONE)
        return claimed

    async def _control_op() -> dict[str, Any]:
        await barrier.wait()
        return await sched.apply_control(
            ControlAction(
                action=op_kind,
                thread_key=tk,
                source="web",
                target=qid,
                text=f"EDITED_{idx}",
                specialist="main",
            )
        )

    claimed, res = await asyncio.gather(_runner_claim(), _control_op())
    assert res["action"] == op_kind.value
    final = await storage.ledger.get_task(qid)
    assert final is not None
    if op_kind == ControlActionKind.QUEUE_EDIT:
        if res["ok"]:
            assert not claimed and final.prompt == f"EDITED_{idx}"
        else:
            assert res["error"] == "already_started"
    elif op_kind == ControlActionKind.QUEUE_DELETE:
        if res["ok"]:
            assert not claimed
            assert final.status == TaskStatus.INTERRUPTED
        else:
            assert claimed or final.status != TaskStatus.QUEUED
    else:
        assert final.status in (
            TaskStatus.INTERRUPTED,
            TaskStatus.RUNNING,
            TaskStatus.DONE,
            TaskStatus.QUEUED,
        )


async def test_cas_race_runner_vs_queue_mutations_200_rounds(
    tmp_path: Path,
) -> None:
    """200 barrier-interleaved CAS races: prompt enters loop at most once."""
    storage = build_ledger_store(tmp_path / "race.db")
    deps = make_scheduler_deps(storage, _GateProvider(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    loop_runs: list[str] = []
    try:
        for idx in range(200):
            await _one_race_round(sched, storage, idx, loop_runs)
    finally:
        await sched.close()
        await storage.close()
    q_entries = sum(1 for p in loop_runs if p.startswith(("Q_", "EDITED_")))
    assert q_entries <= 200


async def test_queue_steer_when_buffer_refuses_never_loses_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support import load_integration_packs

    storage = build_ledger_store(tmp_path / "busy.db")
    runtime = NikaToolRuntime()
    provider = _GateProvider()
    deps = make_scheduler_deps(
        storage, provider, runtime, packs=load_integration_packs(runtime)
    )
    sched = NikaScheduler(deps)
    try:
        t1_id = await sched.ingest(_env("ev_b1", "RUNNING_WISH", tk="web:busy"))
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        q = await storage.ledger.accept_ingress(
            _env("ev_bq", "PRECIOUS_QUEUED_MSG", tk="web:busy", mode="queue")
        )
        assert q.task is not None
        qid = q.task.task_id
        t1 = await storage.ledger.get_task(t1_id)
        assert t1 is not None

        async def _no_steer(*_a: Any, **_k: Any) -> bool:
            return False

        monkeypatch.setattr(sched._loop, "steer", _no_steer)
        monkeypatch.setattr(
            sched._runs, "buffer_steer", lambda *_a, **_k: False
        )
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.QUEUE_STEER,
                thread_key="web:busy",
                source="web",
                target=qid,
                specialist="main",
            )
        )
        assert res["ok"] is False and res["error"] == "turn_busy"
        still = await storage.ledger.get_task(qid)
        assert still is not None
        assert still.status == TaskStatus.QUEUED
        assert still.prompt == "PRECIOUS_QUEUED_MSG"
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()


async def test_queue_mutations_reject_non_ingress_and_non_queued_and_idor(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "idor.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,
                allowlist=frozenset(),
                transport=RecordedFeishuTransport(),
            ),
            auth=auth,
            scheduler=sched,
            ledger=storage.ledger,
            event_bus=deps.event_bus,
        )
    )
    try:
        t1_id = await sched.ingest(_env("ev_i1", "MAIN_RUNNING", tk="web:ida"))
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        q_main = await storage.ledger.accept_ingress(
            _env("ev_qm", "MAIN_Q", tk="web:ida", mode="queue")
        )
        await storage.ledger.set_focus_specialist("web:ida", "coder")
        q_coder = await storage.ledger.accept_ingress(
            _env(
                "ev_qc", "CODER_Q", tk="web:ida", mode="queue",
                specialist="coder",
            )
        )
        q_other = await storage.ledger.accept_ingress(
            _env("ev_qo", "OTHER_THREAD_Q", tk="web:idb", mode="queue")
        )
        dispatch_row = await storage.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=t1_id,
                origin_event_id="ev_i1",
                origin_call_id="call_x",
                thread_key="web:ida",
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.EVAL,
                depth=0,
                prompt="DISPATCH_Q",
            )
        )
        assert q_main.task and q_coder.task and q_other.task

        for kind in (
            ControlActionKind.QUEUE_EDIT,
            ControlActionKind.QUEUE_DELETE,
            ControlActionKind.QUEUE_STEER,
        ):
            # Cross-specialist: main trying to mutate coder's row in same thread
            cross_spec = await sched.apply_control(
                ControlAction(
                    action=kind,
                    thread_key="web:ida",
                    source="web",
                    target=q_coder.task.task_id,
                    text="hijack",
                    specialist="main",
                )
            )
            assert cross_spec["ok"] is False
            # Cross-thread IDOR: thread B trying to mutate thread A's row
            cross_tk = await sched.apply_control(
                ControlAction(
                    action=kind,
                    thread_key="web:idb",
                    source="web",
                    target=q_main.task.task_id,
                    text="hijack",
                    specialist="main",
                )
            )
            assert cross_tk["ok"] is False
            # Non-ingress row (dispatch) must be rejected
            non_ing = await sched.apply_control(
                ControlAction(
                    action=kind,
                    thread_key="web:ida",
                    source="web",
                    target=dispatch_row.task_id,
                    text="hijack",
                    specialist="eval",
                )
            )
            assert non_ing["ok"] is False
            # Non-queued (running) row must be rejected
            running = await sched.apply_control(
                ControlAction(
                    action=kind,
                    thread_key="web:ida",
                    source="web",
                    target=t1_id,
                    text="hijack",
                    specialist="main",
                )
            )
            assert running["ok"] is False

        coder_after = await storage.ledger.get_task(q_coder.task.task_id)
        main_after = await storage.ledger.get_task(q_main.task.task_id)
        assert coder_after is not None and coder_after.prompt == "CODER_Q"
        assert main_after is not None and main_after.prompt == "MAIN_Q"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            unauth = await client.get(
                "/api/threads/web:ida/queue?specialist=main"
            )
            assert unauth.status_code == 401
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            r_main = await client.get(
                "/api/threads/web:ida/queue?specialist=main"
            )
            assert r_main.status_code == 200
            items = r_main.json()["items"]
            assert [i["prompt"] for i in items] == ["MAIN_Q"]
            assert items[0]["position"] == 1
            assert r_main.json()["running_task_id"] == t1_id

            hist = (await client.get("/api/threads/web:ida/history?include_panels=1")).json()
            assert hist["queue_counts"] == {"main": 1, "coder": 1}
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()


async def test_feishu_queue_slash_parity(tmp_path: Path) -> None:
    storage = build_ledger_store(tmp_path / "feishu_q.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    tk = "feishu:dm:oc_q24"
    try:
        await sched.ingest(_env("ev_f1", "T1", tk=tk))
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        await sched.ingest(
            _env("ev_fq1", "first queued item", tk=tk, mode="queue")
        )
        await sched.ingest(
            _env("ev_fq2", "second queued item", tk=tk, mode="queue")
        )

        listed = await handle_feishu_slash_command(
            "/queue",
            thread_key=tk,
            actor_id="ou_owner",
            scheduler=sched,
            ledger=storage.ledger,
        )
        assert listed is not None
        assert "1. first queued item" in listed
        assert "2. second queued item" in listed

        deleted = await handle_feishu_slash_command(
            "/queue del 1",
            thread_key=tk,
            actor_id="ou_owner",
            scheduler=sched,
            ledger=storage.ledger,
        )
        assert deleted is not None and "已删除" in deleted
        remaining = await storage.ledger.list_thread_queue(tk, "main")
        assert [r.prompt for r in remaining] == ["second queued item"]

        steered = await handle_feishu_slash_command(
            "/queue steer 1",
            thread_key=tk,
            actor_id="ou_owner",
            scheduler=sched,
            ledger=storage.ledger,
        )
        assert steered is not None and "插话" in steered
        assert await storage.ledger.list_thread_queue(tk, "main") == []
        provider.gate.set()
        await sched.drain()
        all_users = "\n".join(u for turn in provider.seen_users for u in turn)
        assert "second queued item" in all_users
        assert "first queued item" not in all_users
    finally:
        await sched.close()
        await storage.close()


async def test_queue_endpoint_returns_raw_prompt_to_owner_only(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "red24.db")
    deps = make_scheduler_deps(storage, _GateProvider(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,
                allowlist=frozenset(),
                transport=RecordedFeishuTransport(),
            ),
            auth=auth,
            scheduler=sched,
            ledger=storage.ledger,
            event_bus=deps.event_bus,
        )
    )
    secrets = [
        "AKIA" + "Z" * 16,
        "hf_" + "H" * 36,
        "pypi-" + "P" * 34,
        "npm_" + "N" * 36,
        "github_pat_" + "G" * 24,
        "MIIEPRIVATEKEYBODY",
    ]
    pem = (
        "-----BEGIN RSA "
        + "PRIVATE KEY-----\nMIIEPRIVATEKEYBODY\n-----END RSA "
        + "PRIVATE KEY-----"
    )
    prompt = "keys: " + " ".join(secrets[:-1]) + "\n" + pem
    try:
        await storage.ledger.accept_ingress(
            _env("ev_red", prompt, tk="web:red", mode="queue")
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            unauth = await client.get(
                "/api/threads/web:red/queue?specialist=main"
            )
            assert unauth.status_code in (401, 403)
            assert prompt not in unauth.text

            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            r = await client.get("/api/threads/web:red/queue?specialist=main")
            assert r.status_code == 200
            items = r.json()["items"]
            assert len(items) == 1
            assert items[0]["prompt"] == prompt
            edit = await client.post(
                "/api/threads/web:red/control",
                json={
                    "action": "queue_edit",
                    "target": items[0]["task_id"],
                    "specialist": "main",
                    "text": items[0]["prompt"] + "\nkeep exact secrets",
                },
            )
            assert edit.status_code == 200 and edit.json()["ok"] is True
            saved = await storage.ledger.get_task(items[0]["task_id"])
            assert saved is not None
            assert saved.prompt == prompt + "\nkeep exact secrets"
    finally:
        await sched.close()
        await storage.close()


async def test_queue_steer_awaiting_decision_does_not_hijack_approval(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nd24.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    tk = "web:nd24"
    try:
        t1_id = await sched.ingest(_env("ev_nd1", "WAITING_APPROVAL", tk=tk))
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        q = await storage.ledger.accept_ingress(
            _env("ev_ndq", "QUEUED_BEHIND_DECISION", tk=tk, mode="queue")
        )
        assert q.task is not None
        await storage.ledger.set_task_status(
            t1_id, TaskStatus.NEED_DECISION
        )
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.QUEUE_STEER,
                thread_key=tk,
                source="web",
                target=q.task.task_id,
                specialist="main",
            )
        )
        assert res == {
            "ok": False,
            "action": "queue_steer",
            "error": "awaiting_decision",
        }
        t1_after = await storage.ledger.get_task(t1_id)
        q_after = await storage.ledger.get_task(q.task.task_id)
        assert t1_after is not None
        assert t1_after.status == TaskStatus.NEED_DECISION
        assert q_after is not None and q_after.status == TaskStatus.QUEUED

        reply = await handle_feishu_slash_command(
            "/queue steer 1",
            thread_key=tk,
            actor_id="ou_owner",
            scheduler=sched,
            ledger=storage.ledger,
        )
        assert reply is not None and "拍板" in reply
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()


async def test_queue_steer_cross_thread_runs_independently(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "busy_other.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    try:
        await sched.ingest(
            _env(
                "ev_other",
                "OTHER_THREAD_WORK",
                tk="web:other_room",
                specialist="coder",
            )
        )
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        q = await storage.ledger.accept_ingress(
            _env(
                "ev_mine",
                "MY_CODER_MSG",
                tk="web:my_room",
                mode="queue",
                specialist="coder",
            )
        )
        assert q.task is not None
        q2 = await storage.ledger.accept_ingress(
            _env(
                "ev_mine_2",
                "MY_CODER_MSG_2",
                tk="web:my_room",
                mode="queue",
                specialist="coder",
            )
        )
        assert q2.task is not None
        # Same session: #2 waits behind #1.
        res_behind = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.QUEUE_STEER,
                thread_key="web:my_room",
                source="web",
                target=q2.task.task_id,
                specialist="coder",
            )
        )
        assert res_behind["promoted"] is False
        assert res_behind["position"] == 2
        # Another card's running coder does NOT block this card's session.
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.QUEUE_STEER,
                thread_key="web:my_room",
                source="web",
                target=q.task.task_id,
                specialist="coder",
            )
        )
        assert res == {
            "ok": True,
            "action": "queue_steer",
            "task_id": q.task.task_id,
            "promoted": True,
        }
        provider.gate.set()
        await sched.drain()
        settled = await storage.ledger.get_task(q.task.task_id)
        settled2 = await storage.ledger.get_task(q2.task.task_id)
        assert settled is not None and settled.status == TaskStatus.DONE
        assert settled2 is not None and settled2.status == TaskStatus.DONE
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()


async def test_queue_mode_on_need_decision_never_auto_approves_or_runs(
    tmp_path: Path,
) -> None:
    """Path A + B: queue mode never clears need_decision and waits for approval."""
    from nextloop import ToolCall

    from nika.contracts import ApprovalScope
    from tests.support import load_integration_packs, register_integration_tools

    storage = build_ledger_store(tmp_path / "nd_queue.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    t1_started = asyncio.Event()
    release_t1 = asyncio.Event()

    class _NdProvider:
        def __init__(self) -> None:
            self.calls = 0
            self.prompts: list[str] = []

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            self.calls += 1
            users = [
                str(m.content or "")
                for m in request.messages
                if m.role == "user"
            ]
            self.prompts.append(users[-1] if users else "")
            if self.calls == 1:
                t1_started.set()
                await release_t1.wait()
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "nd1",
                            "report_task",
                            json.dumps(
                                {
                                    "status": "need_decision",
                                    "summary": (
                                        "[NEED_DECISION] git_host_push "
                                        "to origin for 'main' requires "
                                        "a server-side owner approval "
                                        "grant after need_decision "
                                        "confirmation."
                                    ),
                                }
                            ),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)

    provider = _NdProvider()
    deps = make_scheduler_deps(
        storage, provider, runtime, packs=load_integration_packs(runtime)
    )
    sched = NikaScheduler(deps)
    tk = "web:nd_guard"
    try:
        t1 = await sched.ingest(
            _env("ev_nd_t1", "T1_RUN", tk=tk, specialist="coder")
        )
        await asyncio.wait_for(t1_started.wait(), timeout=2)
        # Path B: queued while T1 is running; T1 then settles as need_decision.
        q1 = await sched.ingest(
            _env(
                "ev_nd_q1",
                "Q1_WAIT_FOR_APPROVAL",
                tk=tk,
                mode="queue",
                specialist="coder",
            )
        )
        release_t1.set()
        await asyncio.wait_for(sched.drain(), timeout=3)
        t1_row = await storage.ledger.get_task(t1)
        q1_row = await storage.ledger.get_task(q1)
        assert t1_row is not None and t1_row.status == TaskStatus.NEED_DECISION
        assert t1_row.pending_approval_scope == ApprovalScope.GIT_HOST_PUSH.value
        assert q1_row is not None and q1_row.status == TaskStatus.QUEUED
        assert provider.calls == 1
        assert (
            await storage.ledger.get_next_queued_session_task(q1_row.session_id)
            is None
        )

        # Path A: latest task is need_decision; queue mode must not auto-approve.
        q2 = await sched.ingest(
            _env(
                "ev_nd_q2",
                "Q2_ALSO_WAIT",
                tk=tk,
                mode="queue",
                specialist="coder",
            )
        )
        t1_after_q2 = await storage.ledger.get_task(t1)
        q2_row = await storage.ledger.get_task(q2)
        assert t1_after_q2 is not None
        assert t1_after_q2.status == TaskStatus.NEED_DECISION
        assert t1_after_q2.pending_approval_scope == ApprovalScope.GIT_HOST_PUSH.value
        assert q2_row is not None and q2_row.status == TaskStatus.QUEUED
        assert provider.calls == 1

        # Another card for the same specialist is NOT blocked by this approval.
        other = await sched.ingest(
            _env("ev_nd_other", "OTHER_CARD_OK", tk="web:other_nd", specialist="coder")
        )
        await asyncio.wait_for(sched.drain(), timeout=3)
        other_row = await storage.ledger.get_task(other)
        assert other_row is not None and other_row.status == TaskStatus.DONE
        assert (await storage.ledger.get_task(q1)).status == TaskStatus.QUEUED  # type: ignore[union-attr]

        # Approving resumes T1 and then drains Q1, Q2 in order.
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                actor_id="web_owner",
                target=t1,
                approval_id=t1,
                decision="approve",
            )
        )
        assert res["ok"] is True
        await asyncio.wait_for(sched.drain(), timeout=3)
        settled_q1 = await storage.ledger.get_task(q1)
        settled_q2 = await storage.ledger.get_task(q2)
        assert settled_q1 is not None and settled_q1.status == TaskStatus.DONE
        assert settled_q2 is not None and settled_q2.status == TaskStatus.DONE
        order_idx = []
        for marker in ("[Decision from web:", "Q1_WAIT_FOR_APPROVAL", "Q2_ALSO_WAIT"):
            order_idx.append(
                next(i for i, ptxt in enumerate(provider.prompts) if ptxt.rstrip().endswith(marker) or (marker.startswith('[Decision') and '\n[Decision from web:' in ptxt))
            )
        assert order_idx == sorted(order_idx), provider.prompts
    finally:
        release_t1.set()
        await sched.close()
        await storage.close()


async def test_queue_steer_turn_finish_race_executes_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If active turn finishes mid-steer, CAS prevents double execution."""
    storage = build_ledger_store(tmp_path / "race_steer.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    tk = "web:steer_race"
    try:
        await sched.ingest(_env("ev_sr_t1", "T1_HOLD", tk=tk))
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        q1 = await sched.ingest(
            _env("ev_sr_q1", "Q1_STEER_ONCE", tk=tk, mode="queue")
        )
        claimed_during_steer: list[str] = []

        async def _finish_then_miss_steer(
            session_id: str, content: str, *, input_id: str | None = None
        ) -> bool:
            # Active turn finishes right here, after queued row was CAS-claimed.
            provider.gate.set()
            await asyncio.sleep(0.05)
            row = await storage.ledger.get_task(q1)
            assert row is not None
            claimed_during_steer.append(row.status.value)
            return False

        async def _no_activation(*_a: Any, **_k: Any) -> bool:
            return False

        monkeypatch.setattr(sched._loop, "steer", _finish_then_miss_steer)
        monkeypatch.setattr(sched, "_await_loop_activation_steer", _no_activation)
        monkeypatch.setattr(
            sched._runs, "buffer_steer", lambda *_a, **_k: False
        )
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.QUEUE_STEER,
                thread_key=tk,
                source="web",
                target=q1,
                specialist="main",
            )
        )
        assert res["ok"] is True
        await asyncio.wait_for(sched.drain(), timeout=3)
        assert claimed_during_steer == [TaskStatus.FAILED.value]
        # Exactly T1 + Q1 ran once each; Q1 was rolled back and promoted, never
        # delivered twice.
        assert provider.turn_count == 1  # gate only consumed by T1
        seen = "\n".join(u for turn in provider.seen_users for u in turn)
        assert seen.count("Q1_STEER_ONCE") == 1
        q1_row = await storage.ledger.get_task(q1)
        assert q1_row is not None and q1_row.status == TaskStatus.DONE
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()


async def test_queue_tombstones_use_failed_and_never_hijack_resume_or_retry(
    tmp_path: Path,
) -> None:
    from nika.contracts import QUEUE_DELETED_MARKER, QUEUE_STEERED_MARKER
    from nika.web.http_client_api import _turn_wire_dict

    storage = build_ledger_store(tmp_path / "tomb.db")
    deps = make_scheduler_deps(storage, _GateProvider(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    tk = "web:tomb"
    try:
        t1 = await sched.ingest(_env("ev_tb_t1", "T1", tk=tk))
        q_del = await sched.ingest(
            _env("ev_tb_del", "DEL_ME", tk=tk, mode="queue")
        )
        q_st = await sched.ingest(
            _env("ev_tb_st", "STEER_ME", tk=tk, mode="queue")
        )
        res_del = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.QUEUE_DELETE,
                thread_key=tk,
                source="web",
                target=q_del,
                specialist="main",
            )
        )
        assert res_del["ok"] is True
        res_st = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.QUEUE_STEER,
                thread_key=tk,
                source="web",
                target=q_st,
                specialist="main",
            )
        )
        assert res_st["ok"] is True
        del_row = await storage.ledger.get_task(q_del)
        st_row = await storage.ledger.get_task(q_st)
        assert del_row is not None and del_row.status == TaskStatus.FAILED
        assert del_row.summary == QUEUE_DELETED_MARKER
        assert st_row is not None and st_row.status == TaskStatus.FAILED
        assert st_row.summary == QUEUE_STEERED_MARKER
        assert _turn_wire_dict(del_row)["queue_state"] == QUEUE_DELETED_MARKER
        assert _turn_wire_dict(st_row)["queue_state"] == QUEUE_STEERED_MARKER
        assert await storage.ledger.get_latest_interrupted_task(tk) is None
        assert await storage.ledger.get_latest_failed_task(tk) is None

        await storage.ledger.set_task_status(t1, TaskStatus.INTERRUPTED)
        real = await storage.ledger.get_latest_interrupted_task(tk)
        assert real is not None and real.task_id == t1
    finally:
        await sched.close()
        await storage.close()


async def test_drain_initial_prompt_rereads_latest_edited_ingress(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "toctou.db")
    deps = make_scheduler_deps(storage, _GateProvider(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    tk = "web:toctou"
    try:
        decision = await storage.ledger.accept_ingress(
            _env("ev_tc_1", "STALE_PROMPT", tk=tk, mode="queue")
        )
        assert decision.task is not None
        stale = decision.task
        ok = await storage.ledger.update_queued_prompt(
            stale.task_id,
            thread_key=tk,
            specialist="main",
            prompt="FRESH_EDITED_PROMPT",
        )
        assert ok is True
        rendered = await sched._drain_initial_prompt(stale)
        assert "FRESH_EDITED_PROMPT" in rendered
        assert "STALE_PROMPT" not in rendered
    finally:
        await sched.close()
        await storage.close()


async def test_queue_endpoint_reports_specialist_busy_elsewhere(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "busy_flag.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,
                allowlist=frozenset(),
                transport=RecordedFeishuTransport(),
            ),
            auth=auth,
            scheduler=sched,
            ledger=storage.ledger,
            event_bus=deps.event_bus,
        )
    )
    try:
        await sched.ingest(
            _env(
                "ev_bf_1",
                "OTHER_BUSY",
                tk="web:other_busy",
                specialist="coder",
            )
        )
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        await sched.ingest(
            _env(
                "ev_bf_2",
                "WAIT_HERE",
                tk="web:mine_idle",
                mode="queue",
                specialist="coder",
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            r = await client.get(
                "/api/threads/web:mine_idle/queue?specialist=coder"
            )
            assert r.status_code == 200
            data = r.json()
            assert data["running_task_id"] == ""
            assert data["specialist_busy"] is False
            assert data["parallel_elsewhere"] is True
            assert data["items"][0]["prompt"] == "WAIT_HERE"
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()


async def test_web_attachment_echo_redacts_and_matches_sse_and_history(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "echo_redact.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    store = AttachmentStore(tmp_path / "atts")
    att = store.save_bytes(
        "web:q24", "shot.png", "image/png", b"\x89PNG\r\n\x1a\n"
    )
    secret = "ghp_" + "a1B2" * 6
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,
                allowlist=frozenset(),
                transport=RecordedFeishuTransport(),
            ),
            auth=auth,
            scheduler=sched,
            ledger=storage.ledger,
            event_bus=deps.event_bus,
            attachments=store,
        )
    )
    try:
        t1_id = await sched.ingest(_env("ev_t1_echo", "T1_RUNNING"))
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        async with (
            deps.event_bus.subscribe("web:q24") as bus_q,  # type: ignore[union-attr]
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test.local",
            ) as client,
        ):
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )

            def drain() -> list[Any]:
                out = []
                while not bus_q.empty():
                    out.append(bus_q.get_nowait())
                return out

            # 1. Direct steer with secret + attachment: HTTP and SSE must
            # both redact the secret and share the exact same text.
            r_steer = await client.post(
                "/api/threads/web:q24/messages",
                json={
                    "text": f"use token {secret} now",
                    "attachment_ids": [att.attachment_id],
                    "send_mode": "steer",
                },
            )
            assert r_steer.status_code == 200
            steer_body = r_steer.json()
            assert steer_body["steered"] is True
            assert steer_body["task_id"] == t1_id
            steer_evs = [
                e
                for e in drain()
                if e.kind == "state_sync"
                and e.payload.get("state") == "steered"
            ]
            assert len(steer_evs) == 1
            assert secret not in steer_body["text"]
            assert "[REDACTED]" in steer_body["text"]
            assert "[Attachments]" in steer_body["text"]
            assert secret not in steer_evs[0].payload["text"]
            assert steer_evs[0].payload["text"] == steer_body["text"]

            # 2. Queued message with secret + attachment: HTTP text must
            # match task_started prompt, and queue_steer SSE must redact.
            r_queue = await client.post(
                "/api/threads/web:q24/messages",
                json={
                    "text": f"queued {secret}",
                    "attachment_ids": [att.attachment_id],
                    "send_mode": "queue",
                },
            )
            assert r_queue.status_code == 200
            queue_body = r_queue.json()
            assert queue_body["queued"] is True
            assert queue_body["steered"] is False
            q_evs = drain()
            q_started = next(
                e
                for e in q_evs
                if e.kind == "task_started"
                and e.task_id == queue_body["task_id"]
            )
            assert secret not in queue_body["text"]
            assert "[Attachments]" in queue_body["text"]
            assert queue_body["text"] == q_started.payload["prompt"]

            promoted = await sched.apply_control(
                ControlAction(
                    action=ControlActionKind.QUEUE_STEER,
                    thread_key="web:q24",
                    source="web",
                    target=queue_body["task_id"],
                    specialist="main",
                )
            )
            assert promoted["ok"] is True
            qs_evs = [
                e
                for e in drain()
                if e.kind == "state_sync"
                and e.payload.get("state") == "steered"
                and e.task_id == t1_id
            ]
            assert len(qs_evs) == 1
            assert secret not in qs_evs[0].payload["text"]
            assert qs_evs[0].payload["text"] == queue_body["text"]

            # 3. Auto (START_NEW) after T1 settles: HTTP text, task_started,
            # and /history must agree on the redacted attachment prompt.
            provider.gate.set()
            await asyncio.wait_for(sched.drain(), timeout=2)
            drain()
            r_auto = await client.post(
                "/api/threads/web:q24/messages",
                json={
                    "text": f"fresh {secret}",
                    "attachment_ids": [att.attachment_id],
                    "send_mode": "auto",
                },
            )
            assert r_auto.status_code == 200
            auto_body = r_auto.json()
            assert auto_body["steered"] is False
            a_started = next(
                e
                for e in drain()
                if e.kind == "task_started"
                and e.task_id == auto_body["task_id"]
            )
            assert "[Attachments]" in auto_body["text"]
            assert secret not in auto_body["text"]
            assert auto_body["text"] == a_started.payload["prompt"]
            await asyncio.wait_for(sched.drain(), timeout=2)
            drain()

            hist = await client.get("/api/threads/web:q24/history")
            assert hist.status_code == 200
            hdata = hist.json()
            hturn = next(
                t
                for t in hdata["turns"]
                if t["task_id"] == auto_body["task_id"]
            )
            assert hturn["prompt"] == auto_body["text"]
            hsteer = next(
                e
                for e in hdata["events"]
                if e["kind"] == "state_sync"
                and e["payload"].get("state") == "steered"
                and e["task_id"] == t1_id
            )
            assert secret not in hsteer["payload"]["text"]
            assert hsteer["payload"]["text"] == steer_body["text"]
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()


async def test_watch_steer_state_sync_carries_origin_event_id(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "watch_steer_origin.db")
    provider = _GateProvider()
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    try:
        tid = await sched.ingest(_env("ev_watch_base", "T1_RUNNING"))
        await asyncio.wait_for(provider.first_started.wait(), timeout=2)
        event_bus = deps.event_bus
        assert event_bus is not None
        async with event_bus.subscribe("web:q24") as bus:
            steered_tid = await sched.ingest(
                _env("watch_notify:w42:3", "Watch 触发：目标已更新")
            )
            assert steered_tid == tid
            payload = None
            while not bus.empty():
                ev = bus.get_nowait()
                if (
                    ev.kind == "state_sync"
                    and ev.payload.get("state") == "steered"
                ):
                    payload = ev.payload
                    break
            assert payload is not None
            assert payload["origin_event_id"] == "watch_notify:w42:3"
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()
