"""P1 Slice 1 T10-T11: Vision image IO offload and short-tx search indexing."""

from __future__ import annotations

import asyncio
import base64
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    EventType,
    FinishReason,
    Message,
    NewEvent,
)

import nika.storage.search_index as search_index
from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.models.models import VisionModelProvider
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    chat_message_payload,
)

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMC"
    "AO7Z0ioAAAAASUVORK5CYII="
)


class _FakeHttp:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def post(
        self, url: str, json: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response:
        del url, headers
        self.posts.append(json)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}}
                ]
            },
        )


def _vision_request(*lines: str) -> CandidateRequest:
    return CandidateRequest(
        session_id="sess_vis",
        turn=1,
        step=1,
        messages=tuple(Message(role="user", content=line) for line in lines),
        tools=(),
    )


def _att(path: Path, mime: str = "image/png") -> str:
    return f"- image:{path.name} ({path.name}, {mime}, path={path})"


async def test_t10_vision_offloads_image_io_and_honors_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = tmp_path / "small.png"
    small.write_bytes(_PNG_1X1)
    huge = tmp_path / "huge.png"
    with huge.open("wb") as fh:
        fh.truncate(10 * 1024 * 1024 + 1)
    missing = tmp_path / "missing.png"

    inner = StaticModelProvider()
    http = _FakeHttp()
    provider = VisionModelProvider(
        inner,
        vision=True,
        protocol="openai",
        base_url="https://vision.invalid/v1",
        api_key="sk-test",
        model_id="vis-model",
        http=http,
    )

    read_calls: list[str] = []
    io_entered = threading.Event()
    io_release = threading.Event()
    real_read_bytes = Path.read_bytes

    def _slow_read_bytes(self: Path) -> bytes:
        read_calls.append(self.name)
        if self.name == "slow.png":
            io_entered.set()
            io_release.wait(timeout=3.0)
        time.sleep(0.04)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _slow_read_bytes)

    # 1. >10MB file rejected by stat before read_bytes.
    req_huge = _vision_request(f"look\n{_att(huge)}\n{_att(missing)}")
    cancel = asyncio.Event()
    res_huge = await provider.complete(req_huge, attempt=1, cancel=cancel)
    assert res_huge.content == "ok"
    assert inner.requests, "oversized/missing-only turn must delegate to inner"
    assert http.posts == []
    assert "huge.png" not in read_calls

    # 2. Last non-empty user turn wins; earlier valid image ignored on miss.
    req_last = _vision_request(
        f"early\n{_att(small)}", f"late\n{_att(missing)}"
    )
    await provider.complete(req_last, attempt=1, cancel=asyncio.Event())
    assert len(inner.requests) == 2
    assert http.posts == []

    # 3. Pre-cancelled request returns CANCELLED with zero IO and zero POST.
    read_calls.clear()
    pre_cancel = asyncio.Event()
    pre_cancel.set()
    res_pre = await provider.complete(
        _vision_request(f"img\n{_att(small)}"), attempt=1, cancel=pre_cancel
    )
    assert res_pre.finish_reason == FinishReason.CANCELLED
    assert read_calls == []
    assert http.posts == []

    # 4. Image IO runs off the event loop and cancel mid-read skips POST.
    slow = tmp_path / "slow.png"
    slow.write_bytes(_PNG_1X1)
    mid_cancel = asyncio.Event()
    call_task = asyncio.create_task(
        provider.complete(
            _vision_request(f"img\n{_att(slow)}"), attempt=1, cancel=mid_cancel
        )
    )
    await asyncio.to_thread(io_entered.wait, 2.0)
    t0 = time.perf_counter()
    await asyncio.sleep(0)
    loop_tick_ms = (time.perf_counter() - t0) * 1000.0
    assert loop_tick_ms < 15.0, (
        f"event loop blocked {loop_tick_ms:.1f}ms during image read_bytes"
    )
    mid_cancel.set()
    io_release.set()
    res_mid = await asyncio.wait_for(call_task, timeout=2.0)
    assert res_mid.finish_reason == FinishReason.CANCELLED
    assert http.posts == []

    # 5. Normal vision path still encodes at most 4 valid images in order.
    imgs = []
    for i in range(5):
        p = tmp_path / f"pic{i}.png"
        p.write_bytes(_PNG_1X1 + bytes([i]))
        imgs.append(p)
    prompt = "pics\n" + "\n".join(_att(p) for p in imgs)
    res_ok = await provider.complete(
        _vision_request(prompt), attempt=1, cancel=asyncio.Event()
    )
    assert res_ok.finish_reason == FinishReason.STOP
    assert len(http.posts) == 1
    content = http.posts[0]["messages"][0]["content"]
    image_parts = [c for c in content if c.get("type") == "image_url"]
    assert len(image_parts) == 4
    for i, part in enumerate(image_parts):
        b64 = part["image_url"]["url"].split(",", 1)[1]
        assert base64.b64decode(b64) == _PNG_1X1 + bytes([i])


async def _seed_search_batch(
    storage: Any, *, turns: int = 50, tag: str = "a"
) -> None:
    dec = await storage.ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"ev_{tag}",
            source="web",
            thread_key=f"web:{tag}",
            prompt=f"question {tag}",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    task = dec.task
    epoch, seq, _ = await storage.store.attach_writer(
        task.session_id, force=True
    )
    batch: list[NewEvent] = []
    batch.append(
        NewEvent(
            EventType.INPUT_ACCEPTED,
            1,
            0,
            payload={"input_id": f"ev_{tag}", "content": f"question {tag}"},
        )
    )
    for turn in range(1, turns + 1):
        batch.append(
            NewEvent(
                EventType.USER_MESSAGE,
                turn,
                1,
                payload={
                    "input_id": f"ev_{tag}",
                    **chat_message_payload("user", f"question {tag} {turn}"),
                },
            )
        )
        draft = (
            f"answer {tag} {turn}"
            if turn % 2 == 1
            else f"draft {tag} {turn}"
        )
        batch.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                turn,
                2,
                payload=chat_message_payload("assistant", draft),
            )
        )
        batch.append(
            NewEvent(
                EventType.FINAL_MESSAGE,
                turn,
                3,
                payload={
                    "final_message_id": f"fm_{tag}_{turn}",
                    "content": f"answer {tag} {turn}",
                },
            )
        )
    await storage.store.append(task.session_id, epoch, seq + 1, batch)


async def test_t11_search_index_offloads_cleaning_and_batches_prior_selects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = build_ledger_store(tmp_path / "search.db")
    ledger = storage.ledger
    await _seed_search_batch(storage, turns=50, tag="t11")
    real_prepare = search_index._prepare_doc_text
    entered = threading.Event()
    release = threading.Event()

    def _slow_prepare(text: str) -> tuple[str, int]:
        entered.set()
        release.wait(timeout=5.0)
        return real_prepare(text)

    monkeypatch.setattr(search_index, "_prepare_doc_text", _slow_prepare)
    idx_task: asyncio.Task[int] | None = None
    try:
        idx_task = asyncio.create_task(
            ledger.index_search_backlog(max_rows=500)
        )
        await asyncio.to_thread(entered.wait, 2.0)
        # While CPU text cleaning is in flight, ledger writes must not stall.
        t0 = time.perf_counter()
        await asyncio.wait_for(
            ledger.append_output_event(
                thread_key="web:t11",
                task_id="probe_task",
                session_id="probe_sess",
                specialist="main",
                kind="step",
                payload={"step": 1},
            ),
            timeout=0.25,
        )
        write_ms = (time.perf_counter() - t0) * 1000.0
        assert write_ms < 250.0

        # Independent writer connection must also acquire write lock freely.
        other = sqlite3.connect(str(storage.path), timeout=0.2)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        finally:
            other.close()

        prior_selects: list[str] = []

        def _trace(sql: str) -> None:
            upper = sql.upper()
            if upper.startswith("SELECT") and "FROM SEARCH_DOCS" in upper:
                prior_selects.append(sql)

        def _install_trace() -> None:
            with ledger._lock:
                ledger._conn.set_trace_callback(_trace)

        await ledger._submit(_install_trace)
        release.set()
        indexed = await asyncio.wait_for(idx_task, timeout=5.0)
        assert indexed == 150
        assert len(prior_selects) <= 1, (
            "expected batched prior-content SELECT <=1, "
            f"got {len(prior_selects)}"
        )

        def _stats() -> tuple[int, int, int]:
            with ledger._lock:
                conn = ledger._conn
                wm = int(
                    conn.execute(
                        "SELECT v FROM search_index_state "
                        "WHERE k = 'session_events_rowid'"
                    ).fetchone()[0]
                )
                max_doc_rowid = int(
                    conn.execute(
                        "SELECT COALESCE(MAX(source_rowid), 0) FROM search_docs"
                    ).fetchone()[0]
                )
                max_ev_rowid = int(
                    conn.execute(
                        "SELECT COALESCE(MAX(rowid), 0) FROM session_events"
                    ).fetchone()[0]
                )
                return wm, max_doc_rowid, max_ev_rowid

        wm, max_doc_rowid, max_ev_rowid = await ledger._submit(_stats)
        assert wm == max_ev_rowid
        assert max_doc_rowid <= wm
        assert wm > 0

        # Idempotent re-run at same watermark inserts zero duplicates.
        assert await ledger.index_search_backlog(max_rows=500) == 0
    finally:
        release.set()
        monkeypatch.setattr(search_index, "_prepare_doc_text", real_prepare)
        if idx_task is not None:
            await asyncio.gather(idx_task, return_exceptions=True)
        await storage.close()


async def test_t11b_concurrent_watermark_recheck_prevents_duplicate_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = build_ledger_store(tmp_path / "race.db")
    ledger = storage.ledger
    await _seed_search_batch(storage, turns=10, tag="race")
    real_to_thread = asyncio.to_thread
    both_prepared = asyncio.Event()
    prepared_count = 0

    async def _gated_to_thread(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        nonlocal prepared_count
        result = await real_to_thread(fn, *args, **kwargs)
        if getattr(fn, "__module__", "") == "nika.storage.search_index":
            prepared_count += 1
            if prepared_count >= 2:
                both_prepared.set()
            await asyncio.wait_for(both_prepared.wait(), timeout=2.0)
        return result

    if not hasattr(search_index, "index_search_backlog"):
        pytest.fail("search_index.index_search_backlog missing")

    class _AsyncioProxy:
        @staticmethod
        def to_thread(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
            return _gated_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(search_index, "asyncio", _AsyncioProxy())
    try:
        r1, r2 = await asyncio.gather(
            ledger.index_search_backlog(max_rows=500),
            ledger.index_search_backlog(max_rows=500),
        )
        assert sorted((r1, r2)) == [0, 30]

        def _doc_count() -> int:
            with ledger._lock:
                return int(
                    ledger._conn.execute(
                        "SELECT COUNT(*) FROM search_docs"
                    ).fetchone()[0]
                )

        assert await ledger._submit(_doc_count) == 25
    finally:
        await storage.close()


async def test_t11c_same_batch_assistant_final_ordering_dedup(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "order.db")
    ledger = storage.ledger
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id="ev_order",
            source="web",
            thread_key="web:order",
            prompt="q",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    sid = dec.task.session_id
    epoch, seq, _ = await storage.store.attach_writer(sid, force=True)
    await storage.store.append(
        sid,
        epoch,
        seq + 1,
        [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                1,
                0,
                payload={"input_id": "ev_order", "content": "q"},
            ),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                1,
                payload=chat_message_payload("assistant", "A"),
            ),
            NewEvent(
                EventType.FINAL_MESSAGE,
                1,
                1,
                payload={"final_message_id": "fm_a", "content": "A"},
            ),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                1,
                2,
                payload=chat_message_payload("assistant", "B"),
            ),
        ],
    )
    try:
        await ledger.index_search_backlog(max_rows=500)

        def _docs() -> list[tuple[str, str]]:
            with ledger._lock:
                rows = ledger._conn.execute(
                    "SELECT kind, content FROM search_docs "
                    "WHERE session_id = ? ORDER BY source_rowid ASC",
                    (sid,),
                ).fetchall()
                return [(str(r[0]), str(r[1])) for r in rows]

        assert await ledger._submit(_docs) == [
            ("assistant", "A"),
            ("assistant", "B"),
        ]
    finally:
        await storage.close()


async def test_t11d_snapshot_consistent_under_concurrent_gap_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    storage = build_ledger_store(tmp_path / "gap.db")
    ledger = storage.ledger
    await _seed_search_batch(storage, turns=3, tag="gap")
    gap_sid = await ledger._read_fast(
        lambda conn: str(
            conn.execute(
                "SELECT session_id FROM tasks WHERE thread_key = 'web:gap'"
            ).fetchone()[0]
        )
    )
    real_load_tasks = search_index._load_session_tasks
    injected = False

    def _gap_insert(conn: Any, sids: Any) -> Any:
        nonlocal injected
        grouped = real_load_tasks(conn, sids)
        if not injected:
            injected = True
            other = sqlite3.connect(str(storage.path), isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute(
                    "INSERT INTO session_events("
                    "session_id, seq, turn, step, attempt, writer_epoch, "
                    "event_id, event_type, surface_op, payload_json, "
                    "occurred_at, schema_version"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        gap_sid,
                        999,
                        1,
                        1,
                        1,
                        1,
                        "ev_gap_needle",
                        "user/message",
                        "append",
                        json.dumps(
                            chat_message_payload("user", "needle_in_gap_xyz")
                        ),
                        "2026-01-01T00:00:00+00:00",
                        "1.1",
                    ),
                )
                other.execute("COMMIT")
            finally:
                other.close()
        return grouped

    monkeypatch.setattr(search_index, "_load_session_tasks", _gap_insert)
    try:
        await ledger.index_search_backlog(max_rows=500)
        assert injected
        while await ledger.index_search_backlog(max_rows=500):
            pass
        hits, _ = await ledger.search_messages("needle_in_gap_xyz")
        assert len(hits) == 1, (
            "concurrent gap event was skipped by torn MAX(rowid) snapshot"
        )
    finally:
        await storage.close()


async def test_t11e_snapshot_off_event_loop_and_30ms_tick_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    storage = build_ledger_store(tmp_path / "offloop.db")
    ledger = storage.ledger
    await _seed_search_batch(storage, turns=20, tag="offloop")
    assert ledger._read_conns
    loop_thread = threading.get_ident()
    snap_threads: list[int] = []
    real_snapshot = search_index._snapshot_search_backlog

    def _slow_snapshot(conn: Any, *, max_rows: int, max_bytes: int) -> Any:
        snap_threads.append(threading.get_ident())
        time.sleep(0.06)
        return real_snapshot(conn, max_rows=max_rows, max_bytes=max_bytes)

    monkeypatch.setattr(
        search_index, "_snapshot_search_backlog", _slow_snapshot
    )
    try:
        task = asyncio.create_task(ledger.index_search_backlog(max_rows=500))
        await asyncio.sleep(0.01)
        tick_samples_ms: list[float] = []
        for _ in range(6):
            t0 = time.perf_counter()
            await asyncio.sleep(0.005)
            tick_samples_ms.append(
                (time.perf_counter() - t0 - 0.005) * 1000.0
            )
        await asyncio.wait_for(task, timeout=3.0)
        assert snap_threads and snap_threads[0] != loop_thread, (
            "snapshot ran synchronously on event loop thread"
        )
        # Median (not max) of the 6 sleeps: one CI hiccup cannot fail the run,
        # while a synchronous 60ms snapshot on the loop skews every sample.
        # Local median ~= 0.5ms.
        median_tick_ms = sorted(tick_samples_ms)[len(tick_samples_ms) // 2]
        assert median_tick_ms < 30.0, (median_tick_ms, tick_samples_ms)
        sig = inspect.signature(search_index.index_search_backlog)
        assert sig.parameters["tx_budget_ms"].default == 30.0
    finally:
        await storage.close()
