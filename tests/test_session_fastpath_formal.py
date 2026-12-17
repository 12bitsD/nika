"""Production-code differential / state-machine tests for Nika session fastpath.

Run against coder's worktree (read-only):
  PYTHONPATH=/Users/user/.nika/worktrees/session-fastpath/src \
    /Users/user/.nika/worktrees/session-fastpath/.venv/bin/pytest -v \
    /Users/user/.nika/scratch/test_session_fastpath_formal.py

No mocks of storage or HTTP logic: uses real NikaLedger (temp SQLite),
OutputEventBus, and create_http_app served over httpx.ASGITransport.
The only stub is the unused Feishu scheduler slot (we drive tasks directly
through NikaLedger + OutputEventBus).
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import EventType, NewEvent, SQLiteEventStore, SurfaceOp

from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    TaskKind,
    TaskStatus,
)
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.runtime.rewind_ops import rewind
from nika.storage.db import ChildTaskSpec, NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

_HASH = SingleUserAuth.from_plaintext("pw")._password_hash


class _NoopScheduler:
    """Unused by ledger/event routes under test; required by FeishuAdapter ctor."""


async def _make_client(ledger: NikaLedger, bus: OutputEventBus) -> httpx.AsyncClient:
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopScheduler(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=SingleUserAuth(password_hash=_HASH),
            ledger=ledger,
            event_bus=bus,
        )
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    res = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", res.cookies["nika_session"])
    return client


@dataclass
class SimClient:
    """Spec-compliant browser client: only reads /history, /history/sync (+ SSE tail)."""

    http: httpx.AsyncClient
    tk: str
    epoch: str = ""
    task_rev: int = 0
    watermark: int = -1
    turns: dict[str, dict[str, Any]] = field(default_factory=dict)
    bodies: dict[str, tuple[str, str]] = field(default_factory=dict)  # tid -> (raw, final)
    sys_events: list[dict[str, Any]] = field(default_factory=list)
    last_sync_unchanged: bool = False

    def _reset_task_body(self, tid: str) -> None:
        self.bodies[tid] = ("", "")

    def _apply_ev(self, ev: dict[str, Any]) -> None:
        tid = str(ev.get("task_id") or "")
        kind = ev.get("kind")
        payload = ev.get("payload") or {}
        if not tid:
            self.sys_events.append(ev)
            return
        raw, fin = self.bodies.get(tid, ("", ""))
        if kind == "text_delta":
            raw += str(payload.get("delta") or "")
        elif kind in ("final", "agent_report") and str(payload.get("text") or "").strip():
            fin = str(payload["text"])
        self.bodies[tid] = (raw, fin)

    def _apply_snapshot(self, data: dict[str, Any]) -> None:
        self.epoch = str(data.get("thread_epoch") or "")
        self.task_rev = int(data.get("task_rev") or 0)
        self.watermark = int(data.get("latest_seq") or 0)
        self.turns = {}
        self.bodies = {}
        self.sys_events = []
        for t in data.get("turns") or []:
            tid = str(t["task_id"])
            self.turns[tid] = dict(t)
            self._reset_task_body(tid)
        for ev in data.get("events") or []:
            self._apply_ev(ev)

    async def cold_load(self) -> None:
        r = await self.http.get(f"/api/threads/{self.tk}/history", params={"limit": 40})
        assert r.status_code == 200, r.text
        self._apply_snapshot(r.json())

    async def warm_sync(self) -> None:
        r = await self.http.get(
            f"/api/threads/{self.tk}/history/sync",
            params={
                "thread_epoch": self.epoch,
                "since_seq": self.watermark,
                "since_task_rev": self.task_rev,
                "limit": 40,
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        if data.get("reset") or data.get("epoch_mismatch"):
            self.last_sync_unchanged = False
            self._apply_snapshot(data)
            return
        if data.get("unchanged"):
            self.last_sync_unchanged = True
            return
        self.last_sync_unchanged = False
        for tid in data.get("deleted_task_ids") or []:
            self.turns.pop(str(tid), None)
            self.bodies.pop(str(tid), None)
        replaced = set((data.get("replace_events") or {}).keys())
        for t in data.get("turns") or []:
            tid = str(t["task_id"])
            self.turns[tid] = dict(t)
            if tid in replaced:
                self._reset_task_body(tid)
        for evs in (data.get("replace_events") or {}).values():
            for ev in evs:
                self._apply_ev(ev)
        for ev in data.get("events") or []:
            tid = str(ev.get("task_id") or "")
            if tid in replaced:
                continue
            if int(ev["seq"]) > self.watermark:
                self._apply_ev(ev)
        self.watermark = int(data.get("latest_seq") or 0)
        self.task_rev = int(data.get("task_rev") or self.task_rev)

    async def apply_sse_since_watermark(self, ledger: NikaLedger) -> None:
        """Drain SSE replay equivalent (list_output_events after watermark)."""
        if self.watermark < 0:
            return
        evs = await ledger.list_output_events(self.tk, after_seq=self.watermark, limit=500)
        from nika.runtime.events import _event_wire_dict
        for ev in evs:
            if ev.seq <= self.watermark:
                continue
            self._apply_ev(_event_wire_dict(ev))
            self.watermark = ev.seq

    def view(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "watermark": self.watermark,
            "turns": [
                {
                    "task_id": tid,
                    "status": t.get("status"),
                    "updated_at": t.get("updated_at"),
                    "first_seq": t.get("first_seq"),
                    "last_seq": t.get("last_seq"),
                    "started_at": t.get("started_at", ""),
                    "sender_specialist": t.get("sender_specialist", ""),
                    "summary_preview": t.get("summary_preview", ""),
                    "queue_state": t.get("queue_state", ""),
                    "body": (
                        self.bodies[tid][1]
                        if self.bodies.get(tid, ("", ""))[1]
                        else self.bodies.get(tid, ("", ""))[0]
                    ),
                }
                for tid, t in sorted(
                    self.turns.items(), key=lambda kv: (kv[1].get("first_seq") or 0, kv[0])
                )
            ],
            "sys_kinds": [e.get("kind") for e in self.sys_events],
        }



async def _record_session_turn(store: SQLiteEventStore, task: Any, turn_no: int) -> None:
    epoch, _turn, _seq = await store.attach_writer(task.session_id, force=True)
    seq = (await store.last_seq(task.session_id)) + 1
    await store.append(
        task.session_id,
        epoch,
        seq,
        [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn=turn_no,
                step=0,
                surface_op=SurfaceOp.EPOCH,
                payload={"input_id": task.origin_event_id or task.task_id},
            ),
            NewEvent(
                EventType.USER_MESSAGE,
                turn=turn_no,
                step=0,
                surface_op=SurfaceOp.APPEND,
                payload={"input_id": task.origin_event_id or task.task_id, "text": task.prompt},
            ),
        ],
    )


async def _close_session_turn(store: SQLiteEventStore, task: Any, turn_no: int) -> None:
    epoch, _turn, _seq = await store.attach_writer(task.session_id, force=True)
    seq = (await store.last_seq(task.session_id)) + 1
    await store.append(
        task.session_id,
        epoch,
        seq,
        [
            NewEvent(EventType.ASSISTANT_MESSAGE, turn=turn_no, step=1, surface_op=SurfaceOp.APPEND, payload={"text": "ok"}),
            NewEvent(EventType.TURN_END, turn=turn_no, step=1, surface_op=SurfaceOp.NONE, payload={"finish_reason": "stop"}),
        ],
    )

async def _new_ingress(ledger: NikaLedger, tk: str, idx: int) -> Any:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"{tk}:formal_{idx}",
            source="web",
            thread_key=tk,
            prompt=f"prompt {idx}",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    return dec.task


async def _emit(bus: OutputEventBus, task: Any, kind: str, payload: dict[str, Any]) -> None:
    await bus.emit(
        thread_key=task.thread_key,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist=str(task.specialist),
        kind=kind,  # type: ignore[arg-type]
        payload=payload,
    )


# ---------------------------------------------------------------------------
# GREEN control: normal lifecycle + materialization + rewind + purge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_green_normal_lifecycle_sync_rewind_purge(tmp_path: Path) -> None:
    db_path = tmp_path / "green.db"
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    http = await _make_client(ledger, bus)
    tk = "web:formal_green"
    try:
        t0 = await _new_ingress(ledger, tk, 0)
        await ledger.mark_task_running(t0.task_id)
        await _emit(bus, t0, "task_started", {"kind": "ingress", "prompt": "prompt 0"})
        await _emit(bus, t0, "state_sync", {"state": "running", "started_at": "2026-12-17T00:00:00Z"})
        await _emit(bus, t0, "text_delta", {"step": 1, "delta": "part1 "})
        sim = SimClient(http, tk)
        await sim.cold_load()
        await _emit(bus, t0, "text_delta", {"step": 1, "delta": "part2"})
        await _emit(bus, t0, "final", {"text": "part1 part2"})
        await ledger.settle_delivered(t0.task_id, "m0", "summary 0")
        await ledger.archive_checkpoint(thread_key=tk, task_id=t0.task_id, entries=[])
        await ledger.backfill_thread_projections(tk)
        await ledger.drain_projection_tasks()

        await sim.warm_sync()
        oracle = SimClient(http, tk)
        await oracle.cold_load()
        assert sim.view() == oracle.view()
        assert sim.view()["turns"][0]["body"] == "part1 part2"

        # Liveness: second sync with no writes must report unchanged=True
        await sim.warm_sync()
        assert sim.last_sync_unchanged is True

        # Second turn
        t1 = await _new_ingress(ledger, tk, 1)
        await ledger.mark_task_running(t1.task_id)
        await _emit(bus, t1, "final", {"text": "second answer"})
        await ledger.settle_delivered(t1.task_id, "m1", "summary 1")
        await sim.warm_sync()
        await oracle.cold_load()
        assert sim.view() == oracle.view()

        # Purge -> epoch rotates -> sync resets cleanly
        await ledger.delete_thread_data(tk)
        await sim.warm_sync()
        await oracle.cold_load()
        assert sim.view() == oracle.view()
    finally:
        await http.aclose()
        await ledger.close()




@pytest.mark.asyncio
async def test_green_real_scheduler_rewind_resets_sync_client(tmp_path: Path) -> None:
    """Real NikaScheduler + nextloop SQLiteEventStore + rewind -> /history/sync reset == cold."""
    from nextloop import LoopConfig

    from nika.contracts import SpecialistId
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.scheduler import NikaScheduler
    from nika.skills.packs import SpecialistPack
    from tests.support import (
        ScriptedModelProvider,
        build_ledger_store,
        make_scheduler_deps,
    )

    ws = tmp_path / "ws"
    ws.mkdir()
    storage = build_ledger_store(tmp_path / "rewind_real.db")
    runtime = NikaToolRuntime()
    pack = SpecialistPack(
        specialist=SpecialistId.MAIN,
        tools=frozenset(),
        skills=(),
        loop_config=LoopConfig(system_prompt="main"),
    )
    provider = ScriptedModelProvider(["turn one answer", "turn two answer"])
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, runtime, packs={SpecialistId.MAIN: pack})
    )
    http = await _make_client(storage.ledger, storage.ledger_event_bus if hasattr(storage, "ledger_event_bus") else OutputEventBus(storage.ledger))
    tk = "web:rw_formal"
    try:
        tids = []
        for idx in (1, 2):
            tid = await sched.ingest(
                IngressEnvelope(
                    f"ev_rw_formal_{idx}",
                    "web",
                    tk,
                    f"prompt {idx}",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
            await storage.ledger.archive_checkpoint(thread_key=tk, task_id=tid, entries=[])
            tids.append(tid)
        sim = SimClient(http, tk)
        await sim.cold_load()
        assert len(sim.view()["turns"]) == 2

        await rewind(storage.ledger, storage.store, thread_key=tk, anchor_task_id=tids[0], mode="chat")
        await sim.warm_sync()
        oracle = SimClient(http, tk)
        await oracle.cold_load()
        assert sim.view() == oracle.view()
        assert len(sim.view()["turns"]) == 1
    finally:
        await http.aclose()
        await sched.close()
        await storage.close()


# ---------------------------------------------------------------------------
# RED 1: TaskLateUpdate without output_events (orphan fail / stop / interrupt)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_red_status_update_without_event_stuck_running(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "red_status.db")
    bus = OutputEventBus(ledger)
    http = await _make_client(ledger, bus)
    tk = "web:formal_red_status"
    try:
        t0 = await _new_ingress(ledger, tk, 0)
        await ledger.mark_task_running(t0.task_id)
        await _emit(bus, t0, "text_delta", {"step": 1, "delta": "working..."})
        sim = SimClient(http, tk)
        await sim.cold_load()
        assert sim.view()["turns"][0]["status"] == "running"

        # Direct status transition without any output_events row:
        # identical to scheduler._fail_orphan_consult (scheduler.py:2708) / offline recovery.
        await ledger.set_task_status(t0.task_id, TaskStatus.INTERRUPTED)

        await sim.warm_sync()
        oracle = SimClient(http, tk)
        await oracle.cold_load()
        assert sim.view() == oracle.view(), (
            f"sync returned unchanged={sim.last_sync_unchanged}; "
            f"client status={sim.view()['turns'][0]['status']} "
            f"!= cold status={oracle.view()['turns'][0]['status']}"
        )
    finally:
        await http.aclose()
        await ledger.close()


# ---------------------------------------------------------------------------
# RED 2: Active-task incremental sync loses first_seq / started_at / sender
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_red_active_sync_turn_metadata_matches_cold(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "red_meta.db")
    bus = OutputEventBus(ledger)
    http = await _make_client(ledger, bus)
    tk = "web:formal_red_meta"
    try:
        parent = await ledger.create_card_agent_task(
            ChildTaskSpec(
                thread_key=tk,
                specialist="main",
                kind=TaskKind.DISPATCH,
                prompt="dispatch to coder",
                origin_call_id="call_parent_1",
                parent_task_id=None,
                origin_event_id=None,
                depth=0,
            )
        )
        child = await ledger.create_child_task(
            ChildTaskSpec(
                thread_key=tk,
                specialist="coder",
                kind=TaskKind.DISPATCH,
                prompt="do work",
                parent_task_id=parent.task_id,
                origin_call_id="call_child_1",
                origin_event_id=None,
                depth=1,
            )
        )
        await ledger.mark_task_running(child.task_id)
        await _emit(bus, child, "task_started", {"sender_specialist": "main", "dispatch": {"acceptance": "ok"}})
        await _emit(bus, child, "state_sync", {"state": "running", "started_at": "2026-12-17T01:00:00Z"})
        await _emit(bus, child, "text_delta", {"step": 1, "delta": "chunk-A "})

        sim = SimClient(http, tk)
        await sim.cold_load()
        before = {t["task_id"]: t for t in sim.view()["turns"]}[child.task_id]
        assert before["first_seq"] is not None and before["started_at"] == "2026-12-17T01:00:00Z"

        await _emit(bus, child, "text_delta", {"step": 1, "delta": "chunk-B"})
        await sim.warm_sync()

        oracle = SimClient(http, tk)
        await oracle.cold_load()
        after = {t["task_id"]: t for t in sim.view()["turns"]}[child.task_id]
        truth = {t["task_id"]: t for t in oracle.view()["turns"]}[child.task_id]
        assert sim.view() == oracle.view(), f"active sync metadata drift:\n  sync={after}\n  cold={truth}"
    finally:
        await http.aclose()
        await ledger.close()


# ---------------------------------------------------------------------------
# RED 3: Post-terminal event after projection materialized is missed by sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_red_post_terminal_event_after_materialization(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "red_post_term.db")
    bus = OutputEventBus(ledger)
    http = await _make_client(ledger, bus)
    tk = "web:formal_red_post_term"
    try:
        t0 = await _new_ingress(ledger, tk, 0)
        await ledger.mark_task_running(t0.task_id)
        await _emit(bus, t0, "final", {"text": "done body"})
        await ledger.settle_delivered(t0.task_id, "m0", "summary 0")
        await ledger.archive_checkpoint(thread_key=tk, task_id=t0.task_id, entries=[])
        await ledger.backfill_thread_projections(tk)
        await ledger.drain_projection_tasks()

        sim = SimClient(http, tk)
        await sim.cold_load()

        # Late event persisted after terminal materialization without bumping tasks.updated_at
        # (append_output_events_batch only bumps threads.updated_at; text_delta doesn't even do that).
        await _emit(bus, t0, "attachment", {"url": "file:///tmp/report.pdf", "name": "report.pdf"})
        await sim.warm_sync()

        oracle = SimClient(http, tk)
        await oracle.cold_load()
        assert sim.view() == oracle.view(), (
            f"post-terminal attachment missing from synced client:\n"
            f"  sync last_seq={sim.view()['turns'][0]['last_seq']}\n"
            f"  cold last_seq={oracle.view()['turns'][0]['last_seq']}"
        )
    finally:
        await http.aclose()
        await ledger.close()


# ---------------------------------------------------------------------------
# Seeded state-machine differential trace runner + minimizer
# ---------------------------------------------------------------------------


async def _run_trace(db_path: Path, trace: list[tuple[str, Any]]) -> tuple[bool, str]:
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    http = await _make_client(ledger, bus)
    tk = "web:formal_sm"
    sim = SimClient(http, tk)
    tasks: list[Any] = []
    seq_idx = 0
    try:
        await sim.cold_load()
        for step_no, (action, arg) in enumerate(trace):
            if action == "create_task":
                t = await _new_ingress(ledger, tk, seq_idx)
                seq_idx += 1
                await ledger.mark_task_running(t.task_id)
                await _emit(bus, t, "task_started", {"kind": "ingress", "prompt": t.prompt})
                await _emit(bus, t, "state_sync", {"state": "running", "started_at": "2026-12-17T02:00:00Z"})
                tasks.append(t)
            elif not tasks:
                continue
            elif action == "emit_delta":
                t = await ledger.get_task(tasks[arg % len(tasks)].task_id)
                if t is not None and t.status not in ("done", "failed", "interrupted", "blocked"):
                    await _emit(bus, t, "text_delta", {"step": 1, "delta": f"d{step_no} "})
            elif action == "emit_final":
                t = await ledger.get_task(tasks[arg % len(tasks)].task_id)
                if t is not None and t.status not in ("done", "failed", "interrupted", "blocked"):
                    await _emit(bus, t, "final", {"text": f"final-{step_no}"})
            elif action == "set_status_with_event":
                t = await ledger.get_task(tasks[arg % len(tasks)].task_id)
                if t is not None and t.status not in ("done", "failed", "interrupted", "blocked"):
                    await _emit(bus, t, "state_sync", {"state": "done"})
                    await ledger.settle_delivered(t.task_id, f"m_{step_no}", f"sum {step_no}")
                    await ledger.archive_checkpoint(thread_key=tk, task_id=t.task_id, entries=[])
            elif action == "set_status_without_event":
                t = await ledger.get_task(tasks[arg % len(tasks)].task_id)
                if t is not None and t.status not in ("done", "failed", "interrupted", "blocked"):
                    await ledger.set_task_status(t.task_id, TaskStatus.INTERRUPTED)
            elif action == "materialize":
                await ledger.backfill_thread_projections(tk)
                await ledger.drain_projection_tasks()
            elif action == "daemon_restart_orphan_fail":
                await ledger.drain_projection_tasks()
                await ledger.close()
                await http.aclose()
                store.close()
                store = SQLiteEventStore(str(db_path))
                ledger = NikaLedger(db_path)
                bus = OutputEventBus(ledger)
                http = await _make_client(ledger, bus)
                sim.http = http
                for t in tasks:
                    cur_t = await ledger.get_task(t.task_id)
                    if cur_t is not None and cur_t.status not in ("done", "failed", "interrupted", "blocked"):
                        await ledger.set_task_status(cur_t.task_id, TaskStatus.FAILED)
            elif action == "purge":
                await ledger.delete_thread_data(tk)
                tasks = []

            if action == "client_cold_load":
                await sim.cold_load()
            else:
                await sim.warm_sync()
            oracle = SimClient(http, tk)
            await oracle.cold_load()
            if sim.view() != oracle.view():
                return False, (
                    f"Divergence at step {step_no} ({action}, {arg}):\n"
                    f"  sync_unchanged={sim.last_sync_unchanged}\n"
                    f"  client={json.dumps(sim.view(), ensure_ascii=False)}\n"
                    f"  oracle={json.dumps(oracle.view(), ensure_ascii=False)}"
                )
        return True, ""
    finally:
        if not http.is_closed:
            await http.aclose()
        await ledger.close()
        store.close()


@pytest.mark.asyncio
async def test_state_machine_differential_converges_with_cold_oracle(tmp_path: Path) -> None:
    """Randomized state-machine exploration: sync must match cold oracle after every step."""
    rng = random.Random(20261217)
    actions = [
        "create_task",
        "emit_delta",
        "emit_final",
        "set_status_with_event",
        "set_status_without_event",
        "materialize",
        "client_cold_load",
        "daemon_restart_orphan_fail",
        "purge",
    ]
    failing_trace: list[tuple[str, Any]] | None = None
    fail_msg = ""
    for seed in range(12):
        rng.seed(20261217 + seed)
        trace: list[tuple[str, Any]] = [("create_task", 0)]
        for _ in range(14):
            trace.append((rng.choice(actions), rng.randint(0, 3)))
        ok, msg = await _run_trace(tmp_path / f"sm_{seed}.db", trace)
        if not ok:
            failing_trace = trace
            fail_msg = msg
            break

    assert failing_trace is None, (
        "Differential state-machine divergence:\n" + fail_msg
    )
    return

    # Greedy 1-step deletion shrinker
    cur = failing_trace
    changed = True
    trial = 0
    while changed:
        changed = False
        for i in range(len(cur)):
            if i == 0 and cur[0][0] == "create_task":
                continue
            cand = cur[:i] + cur[i + 1:]
            ok, msg = await _run_trace(tmp_path / f"shrink_{trial}.db", cand)
            trial += 1
            if not ok:
                cur = cand
                fail_msg = msg
                changed = True
                break

    pytest.fail(
        "Minimal production-code counterexample trace:\n  "
        + "\n  ".join(f"{i}. {a}({v})" for i, (a, v) in enumerate(cur))
        + "\n"
        + fail_msg
    )


@pytest.mark.asyncio
async def test_green_active_checkpoint_then_final_sync(tmp_path: Path) -> None:
    """Active turn with >=400 events writes an is_terminal=0 checkpoint on cold load;
    subsequent final + settle + warm_sync must still converge to cold load."""
    ledger = NikaLedger(tmp_path / "green_ckpt.db")
    bus = OutputEventBus(ledger)
    http = await _make_client(ledger, bus)
    tk = "web:formal_ckpt"
    try:
        t0 = await _new_ingress(ledger, tk, 0)
        await ledger.mark_task_running(t0.task_id)
        await _emit(bus, t0, "task_started", {"kind": "ingress"})
        await ledger.append_output_events_batch(
            thread_key=tk,
            task_id=t0.task_id,
            session_id=t0.session_id,
            specialist="main",
            items=[("text_delta", {"step": 1, "delta": f"tok{i} "}) for i in range(410)],
        )
        sim = SimClient(http, tk)
        await sim.cold_load()
        await ledger.drain_projection_tasks()  # persists is_terminal=0 checkpoint

        await _emit(bus, t0, "final", {"text": "all tokens collapsed"})
        await ledger.settle_delivered(t0.task_id, "m_ckpt", "done")
        await sim.warm_sync()
        oracle = SimClient(http, tk)
        await oracle.cold_load()
        assert sim.view() == oracle.view()
    finally:
        await http.aclose()
        await ledger.close()


@pytest.mark.asyncio
async def test_red_scheduler_orphan_consult_fail_missed_by_sync(tmp_path: Path) -> None:
    """Real NikaScheduler._fail_orphan_consult marks orphaned consult FAILED via
    ledger.set_task_status (no output_events) -> /history/sync converges via task_rev."""
    from types import SimpleNamespace

    from nika.runtime.scheduler import NikaScheduler

    ledger = NikaLedger(tmp_path / "red_orphan.db")
    bus = OutputEventBus(ledger)
    http = await _make_client(ledger, bus)
    tk = "web:formal_orphan"
    try:
        await ledger.ensure_thread(tk, "web")
        consult = await ledger.create_child_task(
            ChildTaskSpec(
                thread_key=tk,
                specialist="eval",
                kind=TaskKind.CONSULT,
                prompt="review this",
                parent_task_id=None,
                origin_call_id="call_consult_orphan",
                origin_event_id=None,
                depth=1,
            )
        )
        await ledger.mark_task_running(consult.task_id)
        await _emit(bus, consult, "task_started", {"kind": "consult", "sender_specialist": "main"})
        sim = SimClient(http, tk)
        await sim.cold_load()

        sched: Any = object.__new__(NikaScheduler)
        sched._deps = SimpleNamespace(ledger=ledger)
        changed = await NikaScheduler._fail_orphan_consult(sched, consult)
        assert changed is True

        await sim.warm_sync()
        oracle = SimClient(http, tk)
        await oracle.cold_load()
        assert sim.view() == oracle.view(), (
            f"orphan consult failed on server but sync returned unchanged={sim.last_sync_unchanged}; "
            f"client={sim.view()['turns'][0]['status']} cold={oracle.view()['turns'][0]['status']}"
        )
    finally:
        await http.aclose()
        await ledger.close()
