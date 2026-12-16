"""PR3: tool-arg delta coalescing, 40-turn history paging, paged SSE replay."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import httpx
from nextloop import PreviewEvent, PreviewKind
from starlette.requests import Request

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import (
    _BRIDGE_QUEUE_MAX,
    _DELTA_BYTES_MAX,
    OutputEventBus,
    UnifiedPreviewBridge,
)
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_sse import _format_sse_event, _sse_event_stream
from nika.workspace.workspace_browser import (
    EffectiveRoot,
    collect_touched_files,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _app(ledger: NikaLedger, bus: OutputEventBus) -> Any:
    sched = type("_S", (), {"_deps": type("_D", (), {"packs": {}})()})()
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched, allowlist=frozenset()
            ),
            pocket_adapter=None,
            feishu_verification_token="",
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=ledger,
            event_bus=bus,
            model_router=None,
        )
    )


async def _new_task(ledger: NikaLedger, tk: str, eid: str) -> Any:
    dec = await ledger.accept_ingress(
        IngressEnvelope(eid, "web", tk, "hi", ReplyTarget(ReplyKind.WEB_ONLY))
    )
    assert dec.task is not None
    return dec.task


def _preview(
    task: Any,
    seq: int,
    kind: PreviewKind,
    *,
    step: int = 1,
    attempt: int = 1,
    delta: dict[str, Any] | None = None,
) -> PreviewEvent:
    return PreviewEvent(
        stream_id="s1",
        seq=seq,
        session_id=task.session_id,
        turn=1,
        step=step,
        attempt=attempt,
        kind=kind,
        delta=delta or {},
    )


async def test_tool_arg_fragments_coalesce_lossless_and_preserve_ws_follow(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "tool_coalesce.db")
    bus = OutputEventBus(ledger)
    try:
        task = await _new_task(ledger, "web:tc1", "ev_tc1")
        bridge = UnifiedPreviewBridge(
            bus=bus,
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="coder",
        )
        (tmp_path / "demo").mkdir(exist_ok=True)
        args = json.dumps({"path": "demo/a.py", "content": "x = 1\n" * 220})
        bridge.publish(_preview(task, 1, PreviewKind.ATTEMPT_STARTED))
        step = 12
        seq = 2
        for off in range(0, len(args), step):
            bridge.publish(
                _preview(
                    task,
                    seq,
                    PreviewKind.DELTA,
                    delta={
                        "channel": "tool_call",
                        "index": 0,
                        "name_delta": "write" if off == 0 else "",
                        "arguments_delta": args[off : off + step],
                    },
                )
            )
            seq += 1
        await bridge.flush()

        rows = await ledger.list_output_events(task.thread_key, limit=1000)
        tool_rows = [
            r
            for r in rows
            if r.kind == "step" and r.payload.get("channel") == "tool_call"
        ]
        n_fragments = (len(args) + step - 1) // step
        assert n_fragments > 80
        assert len(tool_rows) < n_fragments // 4, (
            f"expected coalescing, got {len(tool_rows)}/{n_fragments} rows"
        )
        assert "".join(str(r.payload["args_delta"]) for r in tool_rows) == args
        assert all(r.payload.get("name") == "write" for r in tool_rows)

        eff = EffectiveRoot(
            anchor_root=tmp_path,
            root_rel_parts=(),
            root_path=tmp_path,
            display_name="demo",
        )
        follow = collect_touched_files(
            ledger._conn,
            thread_key=task.thread_key,
            eff=eff,
        )
        assert follow["active_dir"].endswith("demo"), follow
        assert any("demo/a.py" in f["path"] for f in follow["files"]), follow
    finally:
        await ledger.close()


def _pub_tool(
    bridge: UnifiedPreviewBridge,
    task: Any,
    start_seq: int,
    *,
    step: int,
    index: int,
    name: str,
    parts: list[str],
    attempt: int = 1,
) -> int:
    seq = start_seq
    for part in parts:
        bridge.publish(
            _preview(
                task,
                seq,
                PreviewKind.DELTA,
                step=step,
                attempt=attempt,
                delta={
                    "channel": "tool_call",
                    "index": index,
                    "name_delta": name,
                    "arguments_delta": part,
                },
            )
        )
        seq += 1
    return seq


async def test_tool_arg_coalesce_respects_step_index_retry_and_close_barriers(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "tool_barriers.db")
    bus = OutputEventBus(ledger)
    try:
        task = await _new_task(ledger, "web:tc2", "ev_tc2")
        bridge = UnifiedPreviewBridge(
            bus=bus,
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="coder",
        )
        seq = 1
        bridge.publish(_preview(task, seq, PreviewKind.ATTEMPT_STARTED, step=1))
        seq += 1
        seq = _pub_tool(
            bridge,
            task,
            seq,
            step=1,
            index=0,
            name="read",
            parts=['{"a":', "1}"],
        )
        seq = _pub_tool(
            bridge,
            task,
            seq,
            step=1,
            index=1,
            name="grep",
            parts=['{"b":', "2}"],
        )
        # Retry barrier: next attempt restarts step 1 tool index 0.
        bridge.publish(
            _preview(
                task,
                seq,
                PreviewKind.ATTEMPT_ENDED,
                step=1,
                attempt=1,
                delta={"will_retry": True},
            )
        )
        seq += 1
        bridge.publish(
            _preview(task, seq, PreviewKind.ATTEMPT_STARTED, step=1, attempt=2)
        )
        seq += 1
        seq = _pub_tool(
            bridge,
            task,
            seq,
            step=1,
            index=0,
            name="read",
            parts=['{"retry":', "true}"],
            attempt=2,
        )
        # Step 2 + close barrier
        bridge.publish(_preview(task, seq, PreviewKind.ATTEMPT_STARTED, step=2))
        seq += 1
        bridge.publish(
            _preview(
                task,
                seq,
                PreviewKind.DELTA,
                step=2,
                delta={
                    "channel": "tool_call",
                    "index": 0,
                    "name_delta": "write",
                    "arguments_delta": '{"c":3}',
                },
            )
        )
        await bridge.flush()

        rows = await ledger.list_output_events(task.thread_key, limit=200)
        segments: list[tuple[int, int, str]] = []
        retry_pos = -1
        for pos, r in enumerate(rows):
            p = r.payload
            if r.kind == "step" and p.get("status") == "retry":
                retry_pos = pos
            if r.kind != "step" or p.get("channel") != "tool_call":
                continue
            key = (int(p["step"]), int(p["index"]))
            if segments and segments[-1][:2] == key:
                prev_s, prev_i, prev_args = segments[-1]
                segments[-1] = (
                    prev_s,
                    prev_i,
                    prev_args + str(p["args_delta"]),
                )
            else:
                segments.append((key[0], key[1], str(p["args_delta"])))
        assert retry_pos > 0
        before_retry = [s for i, s in enumerate(segments) if i < 2]
        assert segments == [
            (1, 0, '{"a":1}'),
            (1, 1, '{"b":2}'),
            (1, 0, '{"retry":true}'),
            (2, 0, '{"c":3}'),
        ]
        del before_retry
    finally:
        await ledger.close()


async def test_tool_arg_full_queue_backpressure_stays_bounded_and_lossless(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "tool_fullq.db")
    bus = OutputEventBus(ledger)
    gate = asyncio.Event()
    entered = asyncio.Event()
    real_emit = bus.emit_batch

    async def _blocked_emit(**kwargs: Any) -> Any:
        entered.set()
        await gate.wait()
        return await real_emit(**kwargs)

    bus.emit_batch = _blocked_emit  # type: ignore[method-assign]
    try:
        task = await _new_task(ledger, "web:tc3", "ev_tc3")
        bridge = UnifiedPreviewBridge(
            bus=bus,
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="coder",
        )
        # Publish a huge single tool call (600KB args in 4KB fragments)
        # plus small filler so the queue overflows while SQLite is gated.
        payload = '{"content":"' + ("x" * 600000) + '"}'
        seq = 1
        bridge.publish(
            _preview(
                task,
                seq,
                PreviewKind.DELTA,
                delta={
                    "channel": "tool_call",
                    "index": 0,
                    "name_delta": "write",
                },
            )
        )
        for off in range(0, len(payload), 4096):
            seq += 1
            bridge.publish(
                _preview(
                    task,
                    seq,
                    PreviewKind.DELTA,
                    delta={
                        "channel": "tool_call",
                        "index": 0,
                        "arguments_delta": payload[off : off + 4096],
                    },
                )
            )
            if seq == 300:
                await asyncio.wait_for(entered.wait(), timeout=2.0)
        for _ in range(_BRIDGE_QUEUE_MAX + 200):
            seq += 1
            bridge.publish(
                _preview(
                    task,
                    seq,
                    PreviewKind.DELTA,
                    delta={
                        "channel": "tool_call",
                        "index": 0,
                        "arguments_delta": "y" * 512,
                    },
                )
            )
        await asyncio.sleep(0.05)
        assert bridge._queue.qsize() <= _BRIDGE_QUEUE_MAX
        for item in list(bridge._queue._queue):  # type: ignore[attr-defined]
            if item is not None and item[0] == "step":
                assert len(str(item[1].get("args_delta", ""))) <= max(
                    _DELTA_BYTES_MAX * 2, 8192
                )
        gate.set()
        await bridge.flush()
        rows = await ledger.list_output_events(task.thread_key, limit=50000)
        got = "".join(
            str(r.payload.get("args_delta", ""))
            for r in rows
            if r.kind == "step" and r.payload.get("channel") == "tool_call"
        )
        want = payload + ("y" * 512) * (_BRIDGE_QUEUE_MAX + 200)
        assert got == want
    finally:
        await ledger.close()


async def test_history_earlier_pages_40_turns_consistent_under_inserts(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "hist_page.db")
    bus = OutputEventBus(ledger)
    tk = "web:hp"
    try:
        base_ids: list[str] = []
        for i in range(130):
            t = await _new_task(ledger, tk, f"ev_hp_{i}")
            base_ids.append(t.task_id)
            await ledger.append_output_events_batch(
                thread_key=tk,
                task_id=t.task_id,
                session_id=t.session_id,
                specialist="main",
                items=[("final", {"text": f"ans {i}"})],
            )
            await ledger.settle_delivered(t.task_id, f"fm_{i}", "done")
        # Force identical created_at on groups of 5 tasks to test tie-breaking.
        await ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET created_at = '2026-05-01T00:00:00+00:00' "
                "WHERE thread_key = ?",
                (tk,),
            )
        )
        nav_js = (REPO_ROOT / "src/nika/web/static/thread_nav.js").read_text()
        assert "/history?turn_limit=0&before_turn=" not in nav_js

        app = _app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            first = (await client.get(f"/api/threads/{tk}/history")).json()
            assert len(first["turns"]) == 40
            assert first["has_more_turns"] is True
            seen = [t["task_id"] for t in first["turns"]]
            cursor = seen[0]
            pages = 0
            while True:
                # Simulate a live turn arriving while user pages backwards.
                await _new_task(ledger, tk, f"ev_live_{pages}")
                r = await client.get(
                    f"/api/threads/{tk}/history",
                    params={"before_turn": cursor, "turn_limit": 40},
                )
                body = r.json()
                turns = body["turns"]
                assert 0 < len(turns) <= 40
                ids = [t["task_id"] for t in turns]
                assert not (set(ids) & set(seen)), "duplicate turn across pages"
                seen = ids + seen
                pages += 1
                if not body["has_more_turns"]:
                    break
                cursor = ids[0]
            assert pages >= 3
            assert seen == base_ids, "pagination lost or reordered turns"
    finally:
        await ledger.close()


class _FakeReq:
    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.headers = headers or {}

    async def is_disconnected(self) -> bool:
        return False


async def test_sse_reconnect_streams_first_page_before_backlog_finishes(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "sse_paged.db")
    bus = OutputEventBus(ledger)
    page2_entered = asyncio.Event()
    page2_release = asyncio.Event()
    calls: list[int] = []
    real_replay = bus.replay

    async def _gated_replay(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            page2_entered.set()
            await page2_release.wait()
        return await real_replay(*args, **kwargs)

    bus.replay = _gated_replay  # type: ignore[method-assign]
    try:
        tk = "web:sse_paged"
        task = await _new_task(ledger, tk, "ev_sp")
        for start in range(0, 1200, 200):
            await ledger.append_output_events_batch(
                thread_key=tk,
                task_id=task.task_id,
                session_id=task.session_id,
                specialist="main",
                items=[
                    ("step", {"step": i + 1, "status": "running"})
                    for i in range(start, start + 200)
                ],
            )
        stream = _sse_event_stream(
            bus,
            cast(Request, _FakeReq()),
            tk,
            after_seq=0,
            max_events=1200,
        )
        agen = stream.__aiter__()
        ping = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        assert ping == b": ping\n\n"
        first_frame = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        assert first_frame.startswith(b"id: 1\n"), first_frame[:40]
        assert len(calls) == 1, (
            "must yield page 1 before fetching the whole backlog"
        )
        # Drain the remaining 199 frames of page 1 (still 1 DB page read), then
        # the 201st pull triggers page 2 which is gated.
        for _ in range(199):
            await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        assert len(calls) == 1

        async def _pull_page2() -> None:
            await agen.__anext__()

        pull_task = asyncio.create_task(_pull_page2())
        await asyncio.wait_for(page2_entered.wait(), timeout=1.0)
        page2_release.set()
        await asyncio.wait_for(pull_task, timeout=1.0)
        rest = [chunk async for chunk in agen]
        assert len(rest) == 999
    finally:
        await ledger.close()


class _RefRun:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []
        self.run: list[Any] = []
        self.run_bytes = 0

    def flush(self) -> None:
        from nika.web.http_sse import _format_merged_run

        if self.run:
            self.chunks.append(_format_merged_run(self.run))
            self.run = []
            self.run_bytes = 0


def _legacy_wire(ev: Any) -> dict[str, Any]:
    payload = (
        ev.payload
        if isinstance(ev.payload, Mapping)
        else {"legacy": ev.payload}
    )
    return {
        "seq": ev.seq,
        "thread_key": ev.thread_key,
        "task_id": ev.task_id,
        "session_id": ev.session_id,
        "specialist": ev.specialist,
        "kind": ev.kind,
        "payload": dict(payload),
        "created_at": ev.created_at,
    }


def _ref_flush_if_needed(state: _RefRun, ev: Any, nb: int) -> None:
    from nika.web.http_sse import (
        _DELTA_COALESCE_MAX_BYTES,
        _DELTA_COALESCE_MAX_EVENTS,
        _same_delta_stream,
    )

    if state.run and (
        not _same_delta_stream(state.run[-1], ev)
        or len(state.run) >= _DELTA_COALESCE_MAX_EVENTS
        or state.run_bytes + nb > _DELTA_COALESCE_MAX_BYTES
    ):
        state.flush()


def _ref_feed(
    state: _RefRun, ev: Any, scanned_so_far: int, remaining: int
) -> tuple[int, bool]:
    seq = ev.seq
    pl = ev.payload if isinstance(ev.payload, Mapping) else {}
    nb = (
        len(str(pl.get("delta") or "").encode())
        if ev.kind == "text_delta"
        else 0
    )
    _ref_flush_if_needed(state, ev, nb)
    if ev.kind == "text_delta":
        state.run.append(ev)
        state.run_bytes += nb
    else:
        state.chunks.append(_format_sse_event(seq, _legacy_wire(ev)))
    done = bool(remaining and scanned_so_far + 1 >= remaining)
    if done:
        state.flush()
    return seq, done


async def _reference_buffered(
    bus: OutputEventBus, tk: str, after_seq: int, remaining: int
) -> list[bytes]:
    from nika.runtime.events import _SSE_REPLAY_PAGE_SIZE

    state = _RefRun()
    cursor = after_seq
    scanned = 0
    while not remaining or scanned < remaining:
        page = await bus.replay(
            tk, after_seq=cursor, limit=_SSE_REPLAY_PAGE_SIZE
        )
        for ev in page:
            cursor, done = _ref_feed(state, ev, scanned, remaining)
            scanned += 1
            if done:
                return state.chunks
        if len(page) < _SSE_REPLAY_PAGE_SIZE:
            break
    state.flush()
    return state.chunks


async def test_sse_replay_byte_equivalent_with_legacy_rows_and_cursor_resume(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "sse_equiv.db")
    bus = OutputEventBus(ledger)
    try:
        tk = "web:sse_eq"
        task = await _new_task(ledger, tk, "ev_seq")
        items: list[tuple[Any, dict[str, Any]]] = []
        for i in range(520):
            if i % 75 == 0:
                items.append(
                    ("step", {"step": i // 75 + 1, "status": "running"})
                )
            elif i % 75 == 74:
                # Legacy-style row: minimal payload without step/channel keys.
                items.append(("state_sync", {"state": "switched"}))
            else:
                items.append(
                    ("text_delta", {"step": i // 75 + 1, "delta": f"tok{i} "})
                )
        await ledger.append_output_events_batch(
            thread_key=tk,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="main",
            items=items,
        )
        # Insert a true legacy row whose payload_json is a plain JSON string.
        max_seq = await ledger._read_fast(
            lambda c: c.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM output_events WHERE thread_key = ?",
                (tk,),
            ).fetchone()[0]
        )
        await ledger._run_write(
            lambda c: c.execute(
                "INSERT INTO output_events (seq, thread_key, task_id, session_id, "
                "specialist, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    max_seq + 1,
                    tk,
                    task.task_id,
                    task.session_id,
                    "main",
                    "state_sync",
                    json.dumps("legacy-note"),
                    "2026-05-01T00:00:00+00:00",
                ),
            )
        )
        total = max_seq + 1
        for after, limit in (
            (0, total),
            (0, 333),
            (197, 250),
            (500, total - 500),
        ):
            expected = await _reference_buffered(bus, tk, after, limit)
            got: list[bytes] = []
            last_seq = after
            async for chunk in _sse_event_stream(
                bus,
                cast(Request, _FakeReq({"last-event-id": str(after)})),
                tk,
                after_seq=after,
                max_events=limit,
            ):
                if chunk.startswith(b"id: "):
                    got.append(chunk)
                    seq = int(chunk.split(b"\n", 1)[0][4:])
                    assert seq > last_seq
                    last_seq = seq
            assert got == expected, f"mismatch at after={after} limit={limit}"
            consumed_max = min(total, after + limit) if limit else total
            assert last_seq == consumed_max
    finally:
        await ledger.close()
