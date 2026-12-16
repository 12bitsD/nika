"""PR3 rework regressions: paced tool-arg coalescing, 57-turn gapless paging,
legacy non-object payload contract, and cycle-distinct Bits baseline."""

from __future__ import annotations

import asyncio
import json
import runpy
import sqlite3
import unittest.mock
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any, cast

import httpx
from nextloop import PreviewEvent, PreviewKind
from starlette.requests import Request

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeClock:
    """Deterministic controllable loop clock for coalescing deadlines."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.real_loop = asyncio.get_running_loop()

    def time(self) -> float:
        return self.now

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real_loop, name)

    def advance(self, dt: float) -> None:
        self.now += dt


def _tool_event(task: Any, seq: int, args: str, name: str = "") -> PreviewEvent:
    return PreviewEvent(
        stream_id="s1",
        seq=seq,
        session_id=task.session_id,
        turn=1,
        step=1,
        attempt=1,
        kind=PreviewKind.DELTA,
        delta={
            "channel": "tool_call",
            "index": 0,
            "name_delta": name,
            "arguments_delta": args,
        },
    )


async def _run_clock_paced(
    ledger: NikaLedger, bus: OutputEventBus, task: Any, pace_ms: int
) -> tuple[list[int], list[Any]]:
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key=task.thread_key,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist="coder",
    )
    clock = _FakeClock()
    bridge._loop = clock  # type: ignore[assignment]
    txs: list[int] = []

    async def _spy(**kwargs: Any) -> Any:
        txs.append(len(kwargs["items"]))
        return []

    async def _no_timer_wait(aw: Any, **_kw: Any) -> Any:
        # _await_stream_more checks deadline - _loop.time() before each await;
        # awaiting the queue directly lets the fake clock drive window expiry.
        return await aw

    async def _paced_publish() -> None:
        for i in range(178):
            bridge.publish(
                _tool_event(task, i + 1, "x" * 12, "write" if i == 0 else "")
            )
            for _ in range(8):
                await asyncio.sleep(0)
            clock.advance(pace_ms / 1000.0)
            await asyncio.sleep(0)

    ledger.append_output_events_batch = _spy  # type: ignore[method-assign]
    try:
        with unittest.mock.patch("asyncio.wait_for", _no_timer_wait):
            await asyncio.create_task(_paced_publish())
            bridge._loop = clock.real_loop
            await bridge.flush()
    finally:
        pass
    rows = [
        r
        for r in await ledger.list_output_events(task.thread_key, limit=1000)
        if r.kind == "step" and r.payload.get("channel") == "tool_call"
    ]
    return txs, rows


async def test_paced_tool_arg_fragments_coalesce_under_controllable_clock(
    tmp_path: Path,
) -> None:
    """178 12-byte fragments at 10ms and 25ms coalesce under a fake clock."""
    ledger = NikaLedger(tmp_path / "paced.db")
    bus = OutputEventBus(ledger)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_p",
                "web",
                "web:paced",
                "go",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task = dec.task
        for pace_ms, max_txs in ((10, 45), (25, 90)):
            await ledger._run_write(
                lambda c: c.execute("DELETE FROM output_events")
            )
            txs, _rows = await _run_clock_paced(ledger, bus, task, pace_ms)
            assert len(txs) <= max_txs, f"pace={pace_ms}ms txs={len(txs)}"
            assert len(txs) == sum(txs) < 178
    finally:
        await ledger.close()


async def _run_real_paced(
    ledger: NikaLedger, bus: OutputEventBus, task: Any, pace_ms: int
) -> dict[str, int]:
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key=task.thread_key,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist="coder",
    )
    txs: list[int] = []
    real_rw = ledger._run_write

    async def _counted(fn: Any) -> Any:
        txs.append(1)
        return await real_rw(fn)

    ledger._run_write = _counted  # type: ignore[method-assign]
    try:
        for i in range(178):
            bridge.publish(
                _tool_event(task, i + 1, "x" * 12, "write" if i == 0 else "")
            )
            if pace_ms:
                await asyncio.sleep(pace_ms / 1000.0)
        await bridge.flush()
    finally:
        ledger._run_write = real_rw  # type: ignore[method-assign]
    rows = await ledger.list_output_events(task.thread_key, limit=1000)
    joined = "".join(
        str(r.payload["args_delta"]) for r in rows if r.kind == "step"
    )
    assert joined == "x" * (12 * 178)
    return {"txs": len(txs), "rows": len(rows)}


async def test_paced_tool_arg_fragments_real_sqlite_10ms_and_25ms(
    tmp_path: Path,
) -> None:
    """Real wall-clock paced arrival (burst / 10ms / 25ms) on real SQLite."""
    ledger = NikaLedger(tmp_path / "paced_real.db")
    bus = OutputEventBus(ledger)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_pr", "web", "web:pr", "go", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec.task is not None
        table: dict[str, dict[str, int]] = {}
        for pace_ms in (0, 10, 25):
            await ledger._run_write(
                lambda c: c.execute("DELETE FROM output_events")
            )
            table[f"{pace_ms}ms"] = await _run_real_paced(
                ledger, bus, dec.task, pace_ms
            )
        print("PACED_TABLE " + json.dumps(table))
        assert table["10ms"]["txs"] < 90, table
        assert table["25ms"]["txs"] < 150, table
        assert table["10ms"]["rows"] < 90, table
    finally:
        await ledger.close()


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


async def test_57_turns_with_early_active_task_paginate_gaplessly(
    tmp_path: Path,
) -> None:
    """57 turns with active turn #2 pinned at turns[0]: JS cursor must page
    through all 57 turns without skipping any, including concurrent inserts."""
    from tests.support import STATIC_URI as _STATIC
    from tests.support import run_web_module as _run_node

    ledger = NikaLedger(tmp_path / "p57.db")
    bus = OutputEventBus(ledger)
    tk = "web:p57"
    try:
        ids: list[str] = []
        for i in range(57):
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    f"ev57_{i}",
                    "web",
                    tk,
                    f"q{i}",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                    requested_specialist="coder" if i == 1 else "main",
                )
            )
            assert dec.task is not None
            ids.append(dec.task.task_id)
            await ledger.append_output_events_batch(
                thread_key=tk,
                task_id=dec.task.task_id,
                session_id=dec.task.session_id,
                specialist="main",
                items=[
                    ("task_started", {"prompt": f"q{i}", "kind": "ingress"}),
                    ("final", {"text": f"a{i}", "final_message_id": f"fm_{i}"}),
                ],
            )
            if i != 1:
                await ledger.settle_delivered(
                    dec.task.task_id, f"fm_{i}", "done"
                )
            else:
                await ledger.mark_task_running(dec.task.task_id)

        app = _app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            first = (await client.get(f"/api/threads/{tk}/history")).json()
            first_ids = [t["task_id"] for t in first["turns"]]
            assert first_ids[0] == ids[1], (
                "active turn #2 stays pinned for display"
            )
            assert first.get("next_before_turn") == ids[17], first.get(
                "next_before_turn"
            )

            def _js_feed_step(pages_json: str) -> dict[str, Any]:
                return cast(
                    dict[str, Any],
                    _run_node(
                        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
                        f"const feed = makeFeedView(FeedView, {{}});\n"
                        f"const pages = {pages_json};\n"
                        "for (let i = 0; i < pages.length; i++) {\n"
                        "  const p = pages[i];\n"
                        "  feed.applyHistory(p.turns, p.events, {\n"
                        "    hasMoreTurns: p.has_more_turns,\n"
                        "    nextBeforeTurn: p.next_before_turn ?? '',\n"
                        "    historicalOnly: i > 0,\n"
                        "  });\n"
                        "}\n"
                        "process.stdout.write(JSON.stringify({\n"
                        "  cursor: feed.oldestTurnId(),\n"
                        "  keys: [...new Set(feed.turns.keys())].filter((k) => k !== '__sys__'),\n"
                        "}));"
                    ),
                )

            pages: list[dict[str, Any]] = [first]
            state = _js_feed_step(json.dumps(pages))
            cursor = state["cursor"]
            assert cursor == ids[17], f"JS cursor {cursor} != {ids[17]}"
            has_more = first["has_more_turns"]
            hops = 0
            while has_more:
                hops += 1
                assert hops <= 5
                await ledger.accept_ingress(
                    IngressEnvelope(
                        f"ev_live_{hops}",
                        "web",
                        tk,
                        "live",
                        ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )

                def _next_main(c: sqlite3.Connection) -> Any:
                    return c.execute(
                        "SELECT task_id FROM tasks WHERE thread_key = ? "
                        "AND specialist = 'main' AND status = 'queued' "
                        "ORDER BY rowid DESC LIMIT 1",
                        (tk,),
                    ).fetchone()

                active_main = await ledger._read_fast(_next_main)
                await ledger.settle_delivered(
                    active_main[0], f"fm_live_{hops}", "ok"
                )
                page = (
                    await client.get(
                        f"/api/threads/{tk}/history",
                        params={"before_turn": cursor, "turn_limit": 40},
                    )
                ).json()
                pages.append(page)
                state = _js_feed_step(json.dumps(pages))
                has_more = page["has_more_turns"]
                cursor = state["cursor"]
            assert set(state["keys"]) == set(ids), (
                f"missing {len(set(ids) - set(state['keys']))} turns"
            )
            assert len(state["keys"]) == 57

            missing = (
                await client.get(
                    f"/api/threads/{tk}/history",
                    params={
                        "before_turn": "task_missing",
                        "turn_limit": 40,
                    },
                )
            ).json()
            assert missing["turns"] == []
            assert missing["has_more_turns"] is False

            # Legacy contract: turn_limit=0&compact=0 still returns all turns.
            legacy = (
                await client.get(
                    f"/api/threads/{tk}/history?turn_limit=0&compact=0"
                )
            ).json()
            assert len(legacy["turns"]) >= 57
    finally:
        await ledger.close()


async def test_legacy_non_object_payloads_replay_via_sse_and_history(
    tmp_path: Path,
) -> None:
    """Executable contract for legacy non-object output_events payloads:
    string / list / number / null are wrapped as {'legacy': raw} without
    crashing SSE replay or /history, preserving the original value."""
    from nika.web.http_sse import _sse_event_stream

    ledger = NikaLedger(tmp_path / "legacy_payloads.db")
    bus = OutputEventBus(ledger)
    tk = "web:legacy_pl"
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_lp", "web", tk, "old", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        sid = dec.task.session_id
        raws = ["plain string", [1, 2, 3], 42, None]

        def _insert_raw(c: sqlite3.Connection, r: Any) -> None:
            c.execute(
                "INSERT INTO output_events (thread_key, task_id, session_id, "
                "specialist, kind, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    tk,
                    tid,
                    sid,
                    "main",
                    "state_sync",
                    json.dumps(r),
                    "2026-05-01T00:00:00+00:00",
                ),
            )

        for raw in raws:
            await ledger._run_write(partial(_insert_raw, r=raw))
        max_seq = await ledger._read_fast(
            lambda c: c.execute(
                "SELECT MAX(seq) FROM output_events"
            ).fetchone()[0]
        )

        class _Req:
            headers: dict[str, str] = {}

            async def is_disconnected(self) -> bool:
                return False

        frames = [
            chunk
            async for chunk in _sse_event_stream(
                bus,
                cast(Request, _Req()),
                tk,
                after_seq=0,
                max_events=int(max_seq),
            )
            if chunk.startswith(b"id: ")
        ]
        decoded = [
            json.loads(c.split(b"data: ", 1)[1].decode())["payload"]
            for c in frames
        ]
        assert decoded == [{"legacy": r} for r in raws]

        app = _app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            hist = (
                await client.get(
                    f"/api/threads/{tk}/history?turn_limit=0&compact=0"
                )
            ).json()
            payloads = [
                e["payload"]
                for e in hist["events"]
                if e["kind"] == "state_sync"
            ]
            assert payloads == [{"legacy": r} for r in raws]
    finally:
        await ledger.close()


def _cycle_item(src: str, dst: str) -> dict[str, str]:
    return {
        "rule_id": "BCS014",
        "file": f"@ROOT@/src/nika/{src}",
        "message": "dependency cycle detected",
        "actual": f"{src} -> {dst}",
        "severity": "violation",
    }


def test_bits_baseline_distinguishes_cycles_instead_of_global_count() -> None:
    """Different dependency cycles must never cancel via a global count."""
    mod = runpy.run_path(str(REPO_ROOT / "scripts" / "check_bits_baseline.py"))
    filter_new = cast(Callable[..., Any], mod["filter_new_violations"])
    base = [_cycle_item("a.py", "b.py")]
    different_cycle = [_cycle_item("c.py", "d.py")]
    new_v, _ = filter_new(base, different_cycle, REPO_ROOT)
    assert len(new_v) == 1, "distinct cycle was masked by global count!"
    # Representative edges of the SAME existing strongly connected component
    # (runtime/scheduler <-> runtime/compact_ops) are not a new cycle.
    same_a = [_cycle_item("runtime/scheduler.py", "runtime/compact_ops.py")]
    same_b = [_cycle_item("runtime/compact_ops.py", "runtime/scheduler.py")]
    new_same, _ = filter_new(same_a, same_b, REPO_ROOT)
    assert new_same == []


def test_feed_view_reset_clears_pagination_cursor() -> None:
    """Switching threads must not leak nextBeforeTurn from the previous thread."""
    from tests.support import STATIC_URI as _STATIC
    from tests.support import run_web_module as _run_node

    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView, {});\n"
        "feed.applyHistory([], [], { hasMoreTurns: true, nextBeforeTurn: 't_old' });\n"
        "const before = feed.oldestTurnId();\n"
        "feed.reset();\n"
        "const after = feed.oldestTurnId();\n"
        "process.stdout.write(JSON.stringify({ before, after }));"
    )
    assert out["before"] == "t_old"
    assert out["after"] == "", out


async def test_parallel_interleaved_tool_arg_fragments_coalesce_per_call(
    tmp_path: Path,
) -> None:
    """Interleaved parallel tool calls (index 0,1,0,1 at 5ms) must coalesce
    within each 50ms window instead of breaking on every index switch."""
    ledger = NikaLedger(tmp_path / "parallel_tools.db")
    bus = OutputEventBus(ledger)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_par",
                "web",
                "web:par",
                "go",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task = dec.task
        bridge = UnifiedPreviewBridge(
            bus=bus,
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="coder",
        )
        txs: list[int] = []
        real_rw = ledger._run_write

        async def _counted(fn: Any) -> Any:
            txs.append(1)
            return await real_rw(fn)

        ledger._run_write = _counted  # type: ignore[method-assign]
        try:
            seq = 0
            for i in range(40):
                for idx, name, ch in ((0, "read", "a"), (1, "grep", "b")):
                    seq += 1
                    bridge.publish(
                        PreviewEvent(
                            stream_id="s1",
                            seq=seq,
                            session_id=task.session_id,
                            turn=1,
                            step=1,
                            attempt=1,
                            kind=PreviewKind.DELTA,
                            delta={
                                "channel": "tool_call",
                                "index": idx,
                                "name_delta": name if i == 0 else "",
                                "arguments_delta": ch * 12,
                            },
                        )
                    )
                    await asyncio.sleep(0.005)
            # Barrier: step 2 fragment must never merge into step 1 rows.
            seq += 1
            bridge.publish(
                PreviewEvent(
                    stream_id="s1",
                    seq=seq,
                    session_id=task.session_id,
                    turn=1,
                    step=2,
                    attempt=1,
                    kind=PreviewKind.DELTA,
                    delta={
                        "channel": "tool_call",
                        "index": 0,
                        "name_delta": "bash",
                        "arguments_delta": "c" * 8,
                    },
                )
            )
            await bridge.flush()
        finally:
            ledger._run_write = real_rw  # type: ignore[method-assign]

        rows = await ledger.list_output_events(task.thread_key, limit=1000)
        tool_rows = [r for r in rows if r.kind == "step"]
        print("PARALLEL_TABLE", {"txs": len(txs), "rows": len(tool_rows)})
        assert len(txs) <= 16, f"interleaved txs={len(txs)} (broke on index)"
        specs = ((0, "read", "a", 480), (1, "grep", "b", 480))
        for idx, name, ch, total in specs:
            call_rows = [
                r
                for r in tool_rows
                if r.payload.get("step") == 1 and r.payload.get("name") == name
            ]
            joined = "".join(str(r.payload["args_delta"]) for r in call_rows)
            assert joined == ch * total, (idx, len(joined))
            assert call_rows and call_rows[0].payload.get("name") == name
        step2 = [r for r in tool_rows if r.payload.get("step") == 2]
        assert len(step2) == 1 and step2[0].payload["args_delta"] == "c" * 8
        assert all(r.payload.get("step") in (1, 2) for r in tool_rows)
    finally:
        await ledger.close()


def test_repeated_substring_tool_name_fragments_are_not_deduped() -> None:
    """Repeated-suffix name chunks ('run_ab' + 'ab') must not be swallowed
    by prev.endswith(delta); empty chunks and cumulative snapshots still work."""
    from nika.runtime.events import _compact_tool_arg_items, _merge_tool_name

    assert _merge_tool_name("run_ab", "ab") == "run_abab"
    assert _merge_tool_name("get_", "et_") == "get_et_"
    assert _merge_tool_name("read_file", "") == "read_file"
    assert _merge_tool_name("read", "read_file") == "read_file"
    items: list[tuple[Any, Any]] = [
        (
            "step",
            {
                "channel": "tool_call",
                "step": 1,
                "index": 0,
                "name": frag,
                "args_delta": "{}",
            },
        )
        for frag in ("run_ab", "ab")
    ]
    out = _compact_tool_arg_items(items)
    assert len(out) == 1
    assert out[0][1]["name"] == "run_abab"


async def test_prefix_repeating_tool_name_chunks_accumulate_verbatim(
    tmp_path: Path,
) -> None:
    """Raw name_delta chunks 're'+'re'+'ad' -> 'reread' and
    'mcp__'+'mcp__read' -> 'mcp__mcp__read' (pure append, no prefix heuristic)."""
    ledger = NikaLedger(tmp_path / "tool_names.db")
    bus = OutputEventBus(ledger)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_tn",
                "web",
                "web:tn",
                "go",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task = dec.task
        bridge = UnifiedPreviewBridge(
            bus=bus,
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="coder",
        )
        seq = 0
        for idx, chunks in (
            (0, ("re", "re", "ad")),
            (1, ("mcp__", "mcp__read")),
        ):
            for chunk in chunks:
                seq += 1
                bridge.publish(
                    PreviewEvent(
                        stream_id="s1",
                        seq=seq,
                        session_id=task.session_id,
                        turn=1,
                        step=1,
                        attempt=1,
                        kind=PreviewKind.DELTA,
                        delta={
                            "channel": "tool_call",
                            "index": idx,
                            "name_delta": chunk,
                            "arguments_delta": "{}",
                        },
                    )
                )
        await bridge.flush()
        rows = [
            r
            for r in await ledger.list_output_events(task.thread_key, limit=100)
            if r.kind == "step" and r.payload.get("channel") == "tool_call"
        ]
        names = {int(r.payload["index"]): str(r.payload["name"]) for r in rows}
        assert names.get(0) == "reread", names
        assert names.get(1) == "mcp__mcp__read", names
    finally:
        await ledger.close()


async def test_full_queue_interleaved_tools_and_close_keep_tail_bounded_tasks(
    tmp_path: Path,
) -> None:
    """Stalled drainer + >4096 interleaved parallel tool fragments and barrier
    bursts followed immediately by flush() must not lose tail events, must
    coalesce full-queue fragments per (step, index), and must not spawn
    unbounded _put_when_drained tasks."""
    ledger = NikaLedger(tmp_path / "fullq.db")
    bus = OutputEventBus(ledger)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_fq",
                "web",
                "web:fq",
                "go",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task = dec.task
        bridge = UnifiedPreviewBridge(
            bus=bus,
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="coder",
        )
        bridge._queue = asyncio.Queue(maxsize=64)
        gate = asyncio.Event()
        entered = asyncio.Event()
        orig_emit = bridge._emit_batch_safely

        async def _blocked_emit(batch: list[Any]) -> None:
            entered.set()
            await gate.wait()
            await orig_emit(batch)

        bridge._emit_batch_safely = _blocked_emit  # type: ignore[method-assign]
        base_tasks = len(asyncio.all_tasks())
        seq = 0
        # Prime the drainer so it blocks on the first batch.
        seq += 1
        bridge.publish(
            PreviewEvent(
                stream_id="s1",
                seq=seq,
                session_id=task.session_id,
                turn=1,
                step=1,
                attempt=1,
                kind=PreviewKind.DELTA,
                delta={
                    "channel": "tool_call",
                    "index": 0,
                    "name_delta": "read",
                    "arguments_delta": "{",
                },
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        for i in range(3000):
            for idx in (0, 1):
                seq += 1
                bridge.publish(
                    PreviewEvent(
                        stream_id="s1",
                        seq=seq,
                        session_id=task.session_id,
                        turn=1,
                        step=1,
                        attempt=1,
                        kind=PreviewKind.DELTA,
                        delta={
                            "channel": "tool_call",
                            "index": idx,
                            "name_delta": "",
                            "arguments_delta": "a" if idx == 0 else "b",
                        },
                    )
                )
            if i % 100 == 0:
                seq += 1
                bridge.publish(
                    PreviewEvent(
                        stream_id="s1",
                        seq=seq,
                        session_id=task.session_id,
                        turn=1,
                        step=1 + (i % 2) + 2,
                        attempt=1,
                        kind=PreviewKind.ATTEMPT_STARTED,
                        delta={},
                    )
                )
        mid_tasks = len(asyncio.all_tasks())
        assert mid_tasks - base_tasks < 30, (
            f"unbounded overflow tasks spawned: {mid_tasks - base_tasks}"
        )
        seq += 1
        bridge.publish(
            PreviewEvent(
                stream_id="s1",
                seq=seq,
                session_id=task.session_id,
                turn=1,
                step=99,
                attempt=1,
                kind=PreviewKind.ATTEMPT_STARTED,
                delta={},
            )
        )
        gate.set()
        await bridge.flush()

        rows = await ledger.list_output_events(task.thread_key, limit=10000)
        assert rows, "no events persisted"
        assert any(
            r.kind == "step" and r.payload.get("step") == 99 for r in rows
        ), (
            "tail event published before flush() was lost!",
            rows[-1].payload if rows else None,
        )
        tool_texts: dict[int, list[str]] = {0: [], 1: []}
        for r in rows:
            if r.kind == "step" and r.payload.get("channel") == "tool_call":
                tool_texts[int(r.payload["index"])].append(
                    str(r.payload["args_delta"])
                )
        assert "".join(tool_texts[0]).endswith("a" * 3000)
        assert "".join(tool_texts[1]) == "b" * 3000
    finally:
        await ledger.close()


class _OverflowWindowRig:
    """Park the drainer mid-batch with both spare _queue capacity and a
    non-empty _overflow_items backlog (queue maxsize 255): after batch 2
    collects _BRIDGE_BATCH_MAX (128) items, _queue holds exactly 128 items
    (spare room) while 19 older events still sit in _overflow_items."""

    def __init__(self, ledger: NikaLedger, task: Any) -> None:
        self.ledger = ledger
        self.task = task
        self.bridge = UnifiedPreviewBridge(
            bus=OutputEventBus(ledger),
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="coder",
        )
        self.bridge._queue = asyncio.Queue(maxsize=255)
        self.first_gate = asyncio.Event()
        self.second_gate = asyncio.Event()
        self.first_entered = asyncio.Event()
        self.second_entered = asyncio.Event()
        self._orig_emit = self.bridge._emit_batch_safely
        self._calls = 0
        emit = self._gated_emit
        self.bridge._emit_batch_safely = emit  # type: ignore[method-assign]

    async def _gated_emit(self, batch: list[Any]) -> None:
        self._calls += 1
        if self._calls == 1:
            self.first_entered.set()
            await self.first_gate.wait()
        elif self._calls == 2:
            self.second_entered.set()
            await self.second_gate.wait()
        await self._orig_emit(batch)

    def publish(self, step: int) -> None:
        self.bridge.publish(
            PreviewEvent(
                stream_id="s1",
                seq=step + 1,
                session_id=self.task.session_id,
                turn=1,
                step=step,
                attempt=1,
                kind=PreviewKind.ATTEMPT_STARTED,
                delta={},
            )
        )

    async def prime(self) -> None:
        self.publish(0)
        await asyncio.wait_for(self.first_entered.wait(), timeout=2.0)
        for step in range(1, 276):
            self.publish(step)
        await asyncio.sleep(0)
        assert len(self.bridge._overflow_items) == 20
        self.first_gate.set()
        await asyncio.wait_for(self.second_entered.wait(), timeout=2.0)
        assert not self.bridge._queue.full()
        assert len(self.bridge._overflow_items) == 19

    async def persisted_steps(self) -> list[Any]:
        rows = await self.ledger.list_output_events(
            self.task.thread_key, limit=1000
        )
        return [
            r.payload.get("step")
            for r in rows
            if r.kind == "step" and r.payload.get("status") == "running"
        ]

    async def close(self) -> None:
        self.second_gate.set()
        bridge = self.bridge
        tasks = [
            t
            for t in (bridge._drainer, bridge._trace_task, bridge._surface_task)
            if t is not None and not t.done()
        ]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with suppress(BaseException):
                await t
        await self.ledger.close()


async def _prime_overflow_rig(tmp_path: Path) -> _OverflowWindowRig:
    ledger = NikaLedger(tmp_path / "fifo.db")
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            "ev_fifo",
            "web",
            "web:fifo",
            "go",
            ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    rig = _OverflowWindowRig(ledger, dec.task)
    await rig.prime()
    return rig


async def test_overflow_backlog_preserves_global_fifo_when_queue_has_room(
    tmp_path: Path,
) -> None:
    """When _overflow_items still holds older events and _queue has spare
    capacity, _enqueue must append behind the overflow backlog instead of
    jumping the line into _queue."""
    rig = await _prime_overflow_rig(tmp_path)
    bridge = rig.bridge
    try:
        rig.publish(276)
        await asyncio.sleep(0)
        rig.second_gate.set()
        await asyncio.wait_for(bridge._queue.join(), timeout=2.0)
        await asyncio.wait_for(bridge.flush(), timeout=2.0)
        assert await rig.persisted_steps() == list(range(277))
    finally:
        await rig.close()


async def test_flush_with_overflow_backlog_and_spare_queue_capacity_drains_all(
    tmp_path: Path,
) -> None:
    """flush() while _overflow_items is non-empty and _queue has spare room
    must not place the close sentinel ahead of overflow items (which strands
    the drainer awaiting _queue.get() forever); every accepted event must be
    persisted in FIFO order before flush() returns."""
    rig = await _prime_overflow_rig(tmp_path)
    bridge = rig.bridge
    try:
        flush_task = asyncio.create_task(bridge.flush())
        await asyncio.wait_for(bridge._close_signalled.wait(), timeout=2.0)
        rig.second_gate.set()
        await asyncio.wait_for(flush_task, timeout=2.0)
        # Post-close publishes are rejected without hanging or reviving tasks.
        rig.publish(999)
        await asyncio.sleep(0)
        assert await rig.persisted_steps() == list(range(276))
    finally:
        await rig.close()
