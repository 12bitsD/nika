"""Issue #24: explicit steer/queue routing, CAS mutations, and /queue API."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelResponse,
)
from support import LedgerStore, build_ledger_store, make_scheduler_deps

from nika.auth import SingleUserAuth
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
from nika.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.feishu_commands import handle_feishu_slash_command
from nika.http_app import HttpDaemonDeps, create_http_app
from nika.ledger_records import ChildTaskSpec
from nika.scheduler import NikaScheduler
from nika.tools import NikaToolRuntime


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
    storage = build_ledger_store(tmp_path / "busy.db")
    deps = make_scheduler_deps(storage, _GateProvider(), NikaToolRuntime())
    sched = NikaScheduler(deps)
    try:
        t1_id = await sched.ingest(_env("ev_b1", "RUNNING_WISH", tk="web:busy"))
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
        monkeypatch.setattr(
            "nika.scheduler.is_wish_prompt", lambda _p: True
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

            hist = (await client.get("/api/threads/web:ida/history")).json()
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


async def test_queue_endpoint_redacts_pem_and_bare_tokens(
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
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            r = await client.get("/api/threads/web:red/queue?specialist=main")
            assert r.status_code == 200
            for needle in secrets:
                assert needle not in r.text, needle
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


async def test_queue_steer_cross_thread_busy_reports_not_promoted(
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
            "promoted": False,
            "reason": "specialist_busy",
        }
        after = await storage.ledger.get_task(q.task.task_id)
        assert after is not None and after.status == TaskStatus.QUEUED
        provider.gate.set()
        await sched.drain()
        settled = await storage.ledger.get_task(q.task.task_id)
        assert settled is not None and settled.status == TaskStatus.DONE
    finally:
        await sched.close()
        await storage.close()
