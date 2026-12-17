"""Issue #31 backend contracts: last_read_seq, global SSE, and history bounds."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    EventType,
    FinalMessage,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
)

from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    TaskStatus,
)
from nika.im.feishu import FeishuAdapter
from nika.runtime.delivery import TaskDeliveryOwner
from nika.runtime.events import OutputEventBus
from nika.runtime.fork_ops import fork_thread
from nika.storage.db import SCHEMA_SQL, NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION, TaskRecord
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_sse import _global_sse_event_stream
from tests.support import build_ledger_store


def _fast_auth() -> SingleUserAuth:
    salt = b"\x00" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"pw-test-31", salt, 1)
    return SingleUserAuth(
        password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}"
    )


@asynccontextmanager
async def _http_env(tmp_path: Path):
    db_file = tmp_path / "nika.storage.db"
    ledger = NikaLedger(db_file)
    store = SQLiteEventStore(str(db_file))
    bus = OutputEventBus(ledger)
    auth = _fast_auth()
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),  # type: ignore[arg-type]
        event_bus=bus,
        auth=auth,
        ledger=ledger,
    )
    app = create_http_app(deps)
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(
            transport=transport, base_url="http://test.local"
        ) as anon,
        httpx.AsyncClient(
            transport=transport, base_url="http://test.local"
        ) as authed,
    ):
        login = await authed.post(
            "/auth/login", json={"password": "pw-test-31"}
        )
        assert login.status_code == 200
        yield anon, authed, ledger, bus, store
    store.close()
    await ledger.close()


async def _seed_ingress(
    ledger: NikaLedger,
    tk: str,
    eid: str,
    prompt: str = "hello",
    source: IngressSource = IngressSource.WEB,
    reply_target: ReplyTarget | None = None,
) -> Any:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=eid,
            source=source,
            thread_key=tk,
            prompt=prompt,
            reply_target=reply_target,  # type: ignore[arg-type]
        )
    )
    assert dec.task is not None
    return dec.task


async def _emit(
    bus: OutputEventBus,
    tk: str,
    task_id: str,
    kind: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    return await bus.emit(
        thread_key=tk,
        task_id=task_id,
        session_id=f"sess-{task_id}",
        specialist="main",
        kind=kind,  # type: ignore[arg-type]
        payload=payload or {},
    )


async def _record_clean_turn(
    store: SQLiteEventStore, sid: str, turn: int, iid: str, text: str
) -> None:
    epoch, last, _ = await store.attach_writer(sid, force=True)
    fm = f"fm_{iid}"
    evs = [
        NewEvent(
            EventType.INPUT_ACCEPTED,
            turn,
            0,
            payload={"input_id": iid, "content": text},
        ),
        NewEvent(EventType.TURN_START, turn, 0),
        NewEvent(EventType.STEP_START, turn, 1),
        NewEvent(
            EventType.USER_MESSAGE,
            turn,
            1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "input_id": iid,
                "message": {"role": "user", "content": text},
            },
        ),
        NewEvent(EventType.STEP_END, turn, 1, payload={"status": "next_step"}),
        NewEvent(EventType.STEP_START, turn, 2),
        NewEvent(
            EventType.ASSISTANT_MESSAGE,
            turn,
            2,
            surface_op=SurfaceOp.APPEND,
            payload={"message": {"role": "assistant", "content": text}},
        ),
        NewEvent(
            EventType.FINAL_MESSAGE,
            turn,
            2,
            payload={"final_message_id": fm, "content": text},
        ),
        NewEvent(EventType.STEP_END, turn, 2, payload={"status": "finalize"}),
        NewEvent(
            EventType.TURN_END,
            turn,
            2,
            payload={"status": "succeeded", "final_message_id": fm},
        ),
    ]
    await store.append(sid, epoch, last + 1, evs)


async def _settle_done(ledger: NikaLedger, task: TaskRecord) -> None:
    await ledger.mark_task_running(task.task_id)
    await ledger.settle_delivered(task.task_id, f"fm_{task.task_id}", "ok")


async def test_p01_schema_v14_migration_idempotent_default_zero(
    tmp_path: Path,
) -> None:
    assert SCHEMA_VERSION >= 20
    fresh = tmp_path / "fresh.db"
    ledger = NikaLedger(fresh)
    try:
        cols = {
            r["name"]: r
            for r in ledger._conn.execute("PRAGMA table_info(threads)")
        }
        assert "last_read_seq" in cols
        assert int(cols["last_read_seq"]["notnull"]) == 1
        assert int(cols["last_read_seq"]["dflt_value"]) == 0
        await _seed_ingress(ledger, "web:p01", "web:1")
        th = await ledger.get_thread("web:p01")
        assert th is not None and th.last_read_seq == 0
    finally:
        await ledger.close()

    # Construct a genuine v13 threads table missing last_read_seq.
    legacy = tmp_path / "v13.db"
    v13_sql = SCHEMA_SQL.replace(
        ",\n    last_read_seq INTEGER NOT NULL DEFAULT 0", ""
    )
    conn = sqlite3.connect(legacy)
    conn.execute("PRAGMA user_version = 13")
    conn.executescript(v13_sql)
    conn.execute(
        "INSERT INTO threads (thread_key, source, last_output_seq, updated_at)"
        " VALUES ('web:legacy', 'web', 42, '2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    for _ in range(2):
        migrated = NikaLedger(legacy)
        try:
            ver = migrated._conn.execute("PRAGMA user_version").fetchone()[0]
            assert int(ver) == SCHEMA_VERSION >= 20
            th = await migrated.get_thread("web:legacy")
            assert th is not None
            assert th.last_read_seq == 0
            assert th.last_output_seq == 42
        finally:
            await migrated.close()


async def test_p02_forked_thread_read_seq_isolated(tmp_path: Path) -> None:
    async with _http_env(tmp_path) as (_anon, authed, ledger, bus, store):
        tk = "web:parent31"
        t1 = await _seed_ingress(ledger, tk, "web:p1", "first")
        await _emit(bus, tk, t1.task_id, "task_started", {"prompt": "first"})
        await _emit(bus, tk, t1.task_id, "final", {"text": "ans1"})
        await _record_clean_turn(store, t1.session_id, 1, "web:p1", "ans")
        await _settle_done(ledger, t1)

        t2 = await _seed_ingress(ledger, tk, "web:p2", "second")
        await _emit(bus, tk, t2.task_id, "task_started", {"prompt": "second"})
        fin2 = await _emit(bus, tk, t2.task_id, "final", {"text": "ans2"})
        await _record_clean_turn(store, t2.session_id, 2, "web:p2", "ans")
        await _settle_done(ledger, t2)
        await ledger.mark_thread_read(tk, 999999)

        parent = await ledger.get_thread(tk)
        assert parent is not None
        assert parent.last_read_seq == fin2.seq

        res = await fork_thread(
            ledger,
            store,
            None,
            thread_key=tk,
            title="forked-31",
        )
        child_tk = res.thread_key
        child = await ledger.get_thread(child_tk)
        assert child is not None and child.last_read_seq == 0

        # New work on the fork leaves old prefix as read and new turn unread.
        child_tasks = await ledger.list_tasks_for_thread(child_tk)
        prefix_max = max(
            ev.seq
            for ev in await ledger.list_output_events(child_tk, limit=100)
        )
        assert prefix_max >= fin2.seq
        await ledger.mark_thread_read(child_tk, prefix_max)
        t3 = await _seed_ingress(ledger, child_tk, "web:p3", "third")
        await _emit(bus, child_tk, t3.task_id, "task_started", {"prompt": "3"})
        fin3 = await _emit(bus, child_tk, t3.task_id, "final", {"text": "ans3"})
        await _settle_done(ledger, t3)

        hist = (await authed.get(f"/api/threads/{child_tk}/history")).json()
        assert hist["last_read_seq"] == prefix_max
        turns = {t["task_id"]: t for t in hist["turns"]}
        assert turns[t3.task_id]["first_seq"] > prefix_max
        assert turns[t3.task_id]["last_seq"] == fin3.seq
        old_turns = [
            t
            for tid, t in turns.items()
            if tid in {x.task_id for x in child_tasks}
        ]
        assert all(t["last_seq"] <= prefix_max for t in old_turns)


async def test_p03_concurrent_read_monotonic_clamped_no_side_effects(
    tmp_path: Path,
) -> None:
    async with _http_env(tmp_path) as (_anon, authed, ledger, bus, store):
        tk = "web:race31"
        t = await _seed_ingress(ledger, tk, "web:r1")
        for _ in range(5):
            await _emit(bus, tk, t.task_id, "step", {"step": 1})
        before = await ledger.get_thread(tk)
        assert before is not None
        max_seq = before.last_output_seq
        assert max_seq > 0
        ev_count_before = len(await ledger.list_output_events(tk, limit=100))

        seqs = [100, 30, 999999, 80] * 5
        rng = list(reversed(seqs[::3])) + seqs
        results = await asyncio.gather(
            *(
                authed.post(f"/api/threads/{tk}/read", json={"seq": s})
                for s in rng
            )
        )
        assert all(r.status_code == 200 for r in results)
        assert all(0 <= r.json()["last_read_seq"] <= max_seq for r in results)
        after = await ledger.get_thread(tk)
        assert after is not None
        assert after.last_read_seq == max_seq
        assert after.updated_at == before.updated_at
        ev_count_after = len(await ledger.list_output_events(tk, limit=100))
        assert ev_count_after == ev_count_before

        # Regression attempt after settle is a no-op.
        back = await authed.post(f"/api/threads/{tk}/read", json={"seq": 1})
        assert back.status_code == 200
        assert back.json()["last_read_seq"] == max_seq

        missing = await authed.post(
            "/api/threads/web:missing31/read", json={"seq": 1}
        )
        assert missing.status_code == 404
        bad = await authed.post(f"/api/threads/{tk}/read", json={"seq": -3})
        assert bad.status_code == 400


async def test_p04_history_etag_invalidation_and_auth(tmp_path: Path) -> None:
    async with _http_env(tmp_path) as (anon, authed, ledger, bus, _store):
        tk = "web:etag31"
        t = await _seed_ingress(ledger, tk, "web:e1")
        e1 = await _emit(bus, tk, t.task_id, "step", {"step": 1})
        e2 = await _emit(bus, tk, t.task_id, "final", {"text": "ok"})
        th0 = await ledger.get_thread(tk)
        assert th0 is not None

        r1 = await authed.get(f"/api/threads/{tk}/history")
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]
        assert r1.json()["last_read_seq"] == 0

        unauth_read = await anon.post(
            f"/api/threads/{tk}/read", json={"seq": e1.seq}
        )
        assert unauth_read.status_code == 401
        unauth_sse = await anon.get("/api/events")
        assert unauth_sse.status_code == 401

        mark = await authed.post(
            f"/api/threads/{tk}/read", json={"seq": e1.seq}
        )
        assert mark.status_code == 200
        assert mark.json()["last_read_seq"] == e1.seq

        r2 = await authed.get(
            f"/api/threads/{tk}/history",
            headers={"If-None-Match": etag1},
        )
        assert r2.status_code == 200
        etag2 = r2.headers["etag"]
        assert etag2 != etag1
        body2 = r2.json()
        assert body2["last_read_seq"] == e1.seq
        assert body2["turns"][0]["first_seq"] == e1.seq
        assert body2["turns"][0]["last_seq"] == e2.seq
        th1 = await ledger.get_thread(tk)
        assert th1 is not None
        assert th1.updated_at == th0.updated_at

        r304 = await authed.get(
            f"/api/threads/{tk}/history",
            headers={"If-None-Match": etag2},
        )
        assert r304.status_code == 304


async def test_p05_feishu_ingress_and_delivery_watermark(
    tmp_path: Path,
) -> None:
    async with _http_env(tmp_path) as (_anon, _authed, ledger, bus, store):
        tk = "feishu:dm:oc_31"
        t1 = await _seed_ingress(
            ledger,
            tk,
            "feishu:om_1",
            source=IngressSource.FEISHU,
            reply_target=ReplyTarget(
                kind=ReplyKind.FEISHU_CARD,
                channel_id="oc_31",
            ),
        )
        e1 = await _emit(bus, tk, t1.task_id, "final", {"text": "old"})
        await _settle_done(ledger, t1)
        await ledger.mark_thread_read(tk, 0)
        th = await ledger.get_thread(tk)
        assert th is not None and th.last_read_seq == 0

        # Incoming Feishu message implies the user is reading on Feishu.
        t2 = await _seed_ingress(
            ledger,
            tk,
            "feishu:om_2",
            source=IngressSource.FEISHU,
            reply_target=ReplyTarget(
                kind=ReplyKind.FEISHU_CARD,
                channel_id="oc_31",
            ),
        )
        th = await ledger.get_thread(tk)
        assert th is not None and th.last_read_seq == e1.seq

        # Web ingress must NOT auto-advance the watermark.
        t_web = await _seed_ingress(ledger, "web:w31", "web:w1")
        await _emit(bus, "web:w31", t_web.task_id, "step", {"step": 1})
        await _seed_ingress(ledger, "web:w31", "web:w2")
        th_web = await ledger.get_thread("web:w31")
        assert th_web is not None and th_web.last_read_seq == 0

        sent: list[str] = []

        class FakeTransport:
            fail = False

            async def send_card(self, dest: str, text: str) -> None:
                if self.fail:
                    raise RuntimeError("feishu send failed")
                sent.append(dest)

            async def send_action_card(
                self, dest: str, text: str, *, meta: Any
            ) -> None:
                if self.fail:
                    raise RuntimeError("feishu send failed")
                sent.append(dest)

        transport = FakeTransport()
        deps = SimpleDeps(
            ledger=ledger,
            event_bus=bus,
            feishu_transport=transport,
            store=store,
        )
        # Successful Feishu delivery advances past the emitted final event.
        t2_running = await ledger.get_task(t2.task_id)
        assert t2_running is not None
        await ledger.mark_task_running(t2.task_id)
        owner = TaskDeliveryOwner(t2_running, deps)  # type: ignore[arg-type]
        msg2 = FinalMessage("fm_2", t2_running.session_id, 1, 1, "done")
        await owner._deliver_output(
            t2_running,
            msg2,
            text="done from nika",
            alert_reason="done",
            orchestrated_child=False,
        )
        assert sent == ["oc_31"]
        th = await ledger.get_thread(tk)
        assert th is not None
        assert th.last_read_seq == th.last_output_seq

        # Failed Feishu delivery does NOT advance the watermark.
        await _emit(bus, tk, t2_running.task_id, "step", {"step": 9})
        unread_ev = await _emit(
            bus, tk, t2_running.task_id, "text_delta", {"text": "unread"}
        )
        await ledger.mark_thread_read(tk, unread_ev.seq - 1)
        t3 = await _seed_ingress(
            ledger,
            tk,
            "feishu:om_3",
            source=IngressSource.FEISHU,
            reply_target=ReplyTarget(
                kind=ReplyKind.FEISHU_CARD,
                channel_id="oc_31",
            ),
        )
        before_fail = (await ledger.get_thread(tk)).last_read_seq
        transport.fail = True
        t3_rec = await ledger.get_task(t3.task_id)
        assert t3_rec is not None
        fail_owner = TaskDeliveryOwner(
            t3_rec,
            deps,  # type: ignore[arg-type]
        )
        msg3 = FinalMessage("fm_3", t3_rec.session_id, 1, 1, "boom")
        with suppress(RuntimeError):
            await fail_owner._deliver_output(
                t3_rec,
                msg3,
                text="boom",
                alert_reason="failed",
                orchestrated_child=False,
            )
        th_after = await ledger.get_thread(tk)
        assert th_after is not None
        assert th_after.last_read_seq == before_fail


class SimpleDeps:
    """Minimal scheduler deps double for TaskDeliveryOwner."""

    def __init__(
        self,
        *,
        ledger: NikaLedger,
        event_bus: OutputEventBus,
        feishu_transport: Any,
        store: Any,
    ) -> None:
        self.ledger = ledger
        self.event_bus = event_bus
        self.feishu_transport = feishu_transport
        self.store = store
        self.pocket_callback_sender = None
        self.runtime = SimpleRuntime()
        self.attachment_path = lambda _att: None


class SimpleRuntime:
    def pop_wiki_receipts(self, _sid: str) -> list[Any]:
        return []

    def pop_cloud_locked(self, _sid: str) -> Any:
        return None


def _parse_sse_frames(raw: str) -> list[tuple[str, int | None, dict]]:
    frames: list[tuple[str, int | None, dict]] = []
    for block in raw.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        event_name = "message"
        event_id: int | None = None
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[7:]
            elif line.startswith("id: "):
                event_id = int(line[4:])
            elif line.startswith("data: "):
                data_lines.append(line[6:])
        if data_lines:
            frames.append(
                (event_name, event_id, json.loads("\n".join(data_lines)))
            )
    return frames


async def test_p06_global_sse_cold_snapshot_filter_and_replay(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "sse31.db")
    bus = OutputEventBus(ledger)
    try:
        tk = "web:sse31"
        t1 = await _seed_ingress(ledger, tk, "web:s1")
        await _seed_ingress(ledger, tk, "web:s2", source=IngressSource.FEISHU)
        t_nd = await ledger.get_active_task(tk)
        await ledger.mark_task_running(t1.task_id)
        old_final = await _emit(bus, tk, t1.task_id, "final", {"text": "old"})
        await _settle_done(ledger, t1)
        assert t_nd is not None

        async with _http_env_sse_client(tmp_path, ledger, bus):
            # Cold start via ?limit=1 (stream stops after 1 lifecycle event)
            # Use direct generator to inspect snapshot + live stream cleanly.
            req = FakeRequest()
            gen = _global_sse_event_stream(
                bus,
                ledger,
                req,
                after_seq=0,
                max_events=3,  # type: ignore[arg-type]
            )
            assert (await anext(gen)).startswith(b": ping")
            snap_raw = (await anext(gen)).decode()
            snap = _parse_sse_frames(snap_raw)
            assert snap[0][0] == "activity_snapshot"
            assert snap[0][2]["cursor"] == old_final.seq
            assert len(snap) == 1

            await _emit(bus, tk, t_nd.task_id, "text_delta", {"text": "a"})
            await _emit(bus, tk, t_nd.task_id, "step", {"step": 1})
            live_final = await _emit(
                bus, tk, t_nd.task_id, "final", {"text": "live"}
            )
            frame = _parse_sse_frames((await anext(gen)).decode())
            assert frame[0][2]["kind"] == "final"
            assert frame[0][1] == live_final.seq
            await gen.aclose()

            # Reconnect with Last-Event-ID must replay only missed lifecycle.
            await _emit(bus, tk, t_nd.task_id, "text_delta", {"text": "b"})
            missed_nd = await _emit(
                bus,
                tk,
                t_nd.task_id,
                "need_decision",
                {"approval_id": t_nd.task_id},
            )
            await _emit(bus, tk, t_nd.task_id, "step", {"step": 2})
            missed_err = await _emit(
                bus, tk, t_nd.task_id, "error", {"message": "x"}
            )
            gen2 = _global_sse_event_stream(
                bus,
                ledger,
                FakeRequest(),  # type: ignore[arg-type]
                after_seq=live_final.seq,
                max_events=3,
            )
            await anext(gen2)  # ping
            raw_nd = (await anext(gen2)).decode()
            raw_err = (await anext(gen2)).decode()
            r_nd = _parse_sse_frames(raw_nd)
            r_err = _parse_sse_frames(raw_err)
            assert [r_nd[0][1], r_err[0][1]] == [missed_nd.seq, missed_err.seq]
            assert r_nd[0][2]["kind"] == "need_decision"
            assert r_err[0][2]["kind"] == "error"
            snap2 = _parse_sse_frames((await anext(gen2)).decode())
            assert snap2[0][0] == "activity_snapshot"
            assert snap2[0][2]["cursor"] >= missed_err.seq
            await gen2.aclose()
    finally:
        await ledger.close()


@asynccontextmanager
async def _http_env_sse_client(
    tmp_path: Path, ledger: NikaLedger, bus: OutputEventBus
):
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),  # type: ignore[arg-type]
        event_bus=bus,
        auth=_fast_auth(),
        ledger=ledger,
    )
    app = create_http_app(deps)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test.local"
    ) as client:
        r = await client.post("/auth/login", json={"password": "pw-test-31"})
        assert r.status_code == 200
        yield client


class FakeRequest:
    async def is_disconnected(self) -> bool:
        return False


async def test_p07_global_sse_256_overflow_exactly_once(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "ov31.db")
    bus = OutputEventBus(ledger)
    try:
        tk = "web:ov31"
        t = await _seed_ingress(ledger, tk, "web:o1")
        gen = _global_sse_event_stream(
            bus,
            ledger,
            FakeRequest(),
            after_seq=0,
            max_events=2,  # type: ignore[arg-type]
        )
        await anext(gen)  # ping
        await anext(gen)  # snapshot; generator now parked on queue.get()

        # Burst A: 300 deltas followed by 1 final.
        for _ in range(300):
            await _emit(bus, tk, t.task_id, "text_delta", {"text": "x"})
        fin_a = await _emit(bus, tk, t.task_id, "final", {"text": "A"})
        frame_a = _parse_sse_frames((await anext(gen)).decode())
        assert [f[1] for f in frame_a] == [fin_a.seq]

        # Burst B: 1 final followed by 300 deltas.
        fin_b = await _emit(bus, tk, t.task_id, "final", {"text": "B"})
        for _ in range(300):
            await _emit(bus, tk, t.task_id, "text_delta", {"text": "y"})
        frame_b = _parse_sse_frames((await anext(gen)).decode())
        assert [f[1] for f in frame_b] == [fin_b.seq]
        await gen.aclose()
    finally:
        await ledger.close()


async def test_p07b_out_of_order_publish_and_sse_secret_leak_guard(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "ooo31.db")
    bus = OutputEventBus(ledger)
    try:
        tk = "web:ooo31"
        t = await _seed_ingress(
            ledger, tk, "web:ooo1", prompt="TOP_SECRET_PROMPT"
        )
        gen = _global_sse_event_stream(
            bus,
            ledger,
            FakeRequest(),
            after_seq=0,
            max_events=1,  # type: ignore[arg-type]
        )
        await anext(gen)  # ping
        await anext(gen)  # snapshot

        # Persist N (final) and N+1 (delta), but broadcast N+1 BEFORE N.
        ev_fin = await ledger.append_output_event(
            thread_key=tk,
            task_id=t.task_id,
            session_id=t.session_id,
            specialist="main",
            kind="final",
            payload={"text": "TOP_SECRET_FINAL_BODY", "alert_reason": "done"},
        )
        ev_delta = await ledger.append_output_event(
            thread_key=tk,
            task_id=t.task_id,
            session_id=t.session_id,
            specialist="main",
            kind="text_delta",
            payload={"delta": "TOP_SECRET_DELTA"},
        )
        bus._broadcast(tk, ev_delta)
        bus._broadcast(tk, ev_fin)
        raw = (await anext(gen)).decode()
        frames = _parse_sse_frames(raw)
        assert [f[1] for f in frames] == [ev_fin.seq]
        for secret in (
            "TOP_SECRET_PROMPT",
            "TOP_SECRET_FINAL_BODY",
            "TOP_SECRET_DELTA",
        ):
            assert secret not in raw
        await gen.aclose()

        # Overflow triggered while only the higher delta was broadcast must
        # still recover the lower final from SQLite.
        gen2 = _global_sse_event_stream(
            bus,
            ledger,
            FakeRequest(),
            after_seq=ev_fin.seq,
            max_events=1,  # type: ignore[arg-type]
        )
        await anext(gen2)
        await anext(
            gen2
        )  # snapshot at ev_delta.seq? cursor=max(after_seq, snap)
        fin2 = await ledger.append_output_event(
            thread_key=tk,
            task_id=t.task_id,
            session_id=t.session_id,
            specialist="main",
            kind="final",
            payload={"text": "RECOVER_ME", "alert_reason": "done"},
        )
        deltas = []
        for _ in range(300):
            d = await ledger.append_output_event(
                thread_key=tk,
                task_id=t.task_id,
                session_id=t.session_id,
                specialist="main",
                kind="text_delta",
                payload={"delta": "x"},
            )
            deltas.append(d)
            bus._broadcast(tk, d)
        # Broadcast fin2 last (out of order), after queue already overflowed.
        bus._broadcast(tk, fin2)
        raw2 = (await anext(gen2)).decode()
        frames2 = _parse_sse_frames(raw2)
        assert [f[1] for f in frames2] == [fin2.seq]
        assert "RECOVER_ME" not in raw2
        await gen2.aclose()
    finally:
        await ledger.close()


async def test_p08_windowed_turn_seq_bounds_and_above_window(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "win31.db")
    ledger = storage.ledger
    storage.store.close()
    bus = OutputEventBus(ledger)
    try:
        tk = "web:win31"
        first_turn_seqs: tuple[int, int] | None = None
        for idx in range(45):
            t = await _seed_ingress(ledger, tk, f"web:w{idx}", f"q{idx}")
            start = await _emit(bus, tk, t.task_id, "task_started", {})
            for s in range(12):
                await _emit(bus, tk, t.task_id, "text_delta", {"text": f"d{s}"})
            fin = await _emit(bus, tk, t.task_id, "final", {"text": "ok"})
            await _settle_done(ledger, t)
            if idx == 0:
                first_turn_seqs = (start.seq, fin.seq)

        deps = HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=None,
                allowlist=frozenset(),  # type: ignore[arg-type]
            ),
            event_bus=bus,
            auth=_fast_auth(),
            ledger=ledger,
        )
        app = create_http_app(deps)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            await client.post("/auth/login", json={"password": "pw-test-31"})
            assert first_turn_seqs is not None
            await client.post(
                f"/api/threads/{tk}/read",
                json={"seq": first_turn_seqs[0]},
            )
            r = await client.get(f"/api/threads/{tk}/history")
            assert r.status_code == 200
            data = r.json()
            assert data["has_more_turns"] is True
            assert len(data["turns"]) == 40
            loaded_first = data["turns"][0]["first_seq"]
            assert data["last_read_seq"] < loaded_first
            for turn in data["turns"]:
                assert 0 < turn["first_seq"] <= turn["last_seq"]

            older = await client.get(
                f"/api/threads/{tk}/history",
                params={"before_turn": data["turns"][0]["task_id"]},
            )
            assert older.status_code == 200
            old_turns = older.json()["turns"]
            assert old_turns[0]["first_seq"] == first_turn_seqs[0]
            assert old_turns[0]["last_seq"] == first_turn_seqs[1]
    finally:
        await ledger.close()


def test_blocked_ingress_superseded_by_user_reply(tmp_path: Path) -> None:
    async def _run() -> None:
        storage = build_ledger_store(tmp_path / "blk.db")
        ledger = storage.ledger
        try:
            e1 = IngressEnvelope(
                event_id="blk-e1",
                thread_key="web:blk31",
                source=IngressSource.WEB,
                prompt="first",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
            d1 = await ledger.accept_ingress(e1)
            assert d1.task is not None
            t1 = d1.task.task_id
            await ledger.mark_task_running(t1)
            await ledger.set_task_status(t1, TaskStatus.BLOCKED)
            attn_before = await ledger.list_attention_tasks()
            assert not any(t.task_id == t1 for t in attn_before)

            # User replies on same card: historical blocked turn stays blocked.
            e2 = IngressEnvelope(
                event_id="blk-e2",
                thread_key="web:blk31",
                source=IngressSource.WEB,
                prompt="continue",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
            d2 = await ledger.accept_ingress(e2)
            assert d2.task is not None
            t2 = d2.task.task_id
            assert t2 != t1
            old = await ledger.get_task(t1)
            assert old is not None
            assert old.status == TaskStatus.BLOCKED
            await ledger.mark_task_running(t2)
            await ledger.set_task_status(t2, TaskStatus.DONE)
            attn_after = await ledger.list_attention_tasks()
            assert not any(t.task_id == t1 for t in attn_after)
            assert not any(t.task_id == t2 for t in attn_after)
        finally:
            storage.store.close()
            await ledger.close()

    asyncio.run(_run())


def test_read_preserves_history_cache_and_sse_epoch_reset(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        from nika.runtime.history_view import HISTORY_CACHE

        async with _http_env(tmp_path) as (_anon, authed, ledger, bus, store):
            await ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ep-1",
                    thread_key="web:epoch",
                    source=IngressSource.WEB,
                    prompt="hi",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            from types import SimpleNamespace

            HISTORY_CACHE.put(
                "ep-task-1",
                "t1",
                [
                    SimpleNamespace(  # type: ignore[list-item]
                        seq=1,
                        thread_key="web:epoch",
                        task_id="ep-task-1",
                        session_id="s1",
                        specialist="main",
                        kind="final",
                        payload={},
                        created_at="t1",
                    )
                ],
            )
            r = await authed.post(
                "/api/threads/web:epoch/read", json={"seq": 1}
            )
            assert r.status_code == 200
            assert HISTORY_CACHE.get("ep-task-1", "t1") is not None

            max_seq = await ledger.max_global_output_seq()
            # Client cursor far ahead of server (DB reset/restore).
            req = httpx.Request("GET", "http://test.local/api/events")

            async def _not_disconnected() -> bool:
                return False

            req.is_disconnected = _not_disconnected  # type: ignore[attr-defined]
            gen = _global_sse_event_stream(
                bus,
                ledger,
                req,
                after_seq=max_seq + 500,
                max_events=2,  # type: ignore[arg-type]
            )
            first = await anext(gen)
            assert first == b": ping\n\n"
            snap_frame = await anext(gen)
            assert snap_frame.startswith(b"event: activity_snapshot\n")
            assert f'"cursor": {max_seq}'.encode() in snap_frame
            # Emit new live events after subscription + snapshot.
            for tid in ("ep-live-1", "ep-live-2"):
                await bus.emit(
                    thread_key="web:epoch",
                    task_id=tid,
                    session_id="s1",
                    specialist="main",
                    kind="final",
                    payload={"alert_reason": "done"},
                )
            frames = [snap_frame]
            async for chunk in gen:
                frames.append(chunk)
            await gen.aclose()
            text = b"".join(frames).decode()
            assert "event: activity_snapshot" in text
            assert '"task_id": "ep-live-1"' in text
            assert '"task_id": "ep-live-2"' in text
            store.close()

    asyncio.run(_run())


def test_r2_backend_blocked_ingress_preserved_on_new_reply(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        storage = build_ledger_store(tmp_path / "blk_fix.db")
        ledger = storage.ledger
        try:
            e1 = IngressEnvelope(
                event_id="blk-fix-e1",
                thread_key="web:blkfix",
                source=IngressSource.WEB,
                prompt="plan first",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
            d1 = await ledger.accept_ingress(e1)
            assert d1.task is not None
            t1 = d1.task.task_id
            await ledger.mark_task_running(t1)
            await ledger.set_task_status(t1, TaskStatus.BLOCKED)
            # Settled blocked tasks are not pending approvals in SSE snapshot.
            attn_before = await ledger.list_attention_tasks()
            assert not any(t.task_id == t1 for t in attn_before)

            e2 = IngressEnvelope(
                event_id="blk-fix-e2",
                thread_key="web:blkfix",
                source=IngressSource.WEB,
                prompt="continue",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
            d2 = await ledger.accept_ingress(e2)
            assert d2.task is not None
            old = await ledger.get_task(t1)
            assert old is not None
            assert old.status == TaskStatus.BLOCKED
        finally:
            storage.store.close()
            await ledger.close()

    asyncio.run(_run())
