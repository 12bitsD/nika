"""Bounded-model & property tests for PR3: byte-exact SSE replay, tool-arg
coalescer barrier invariants, and monotone gapless history pagination."""

from __future__ import annotations

import itertools
import random
import sqlite3
from pathlib import Path
from typing import Any, cast

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.db import NikaLedger
from nika.events import (
    _DELTA_BATCH_MAX,
    _DELTA_BYTES_MAX,
    OutputEventBus,
    _compact_tool_arg_items,
)
from nika.history_view import paginate_turn_window_sql, select_turn_window
from nika.http_sse import _iter_replay_since, _ReplayCursor


def _sym_item(sym: int) -> tuple[Any, dict[str, Any]]:
    if sym == 0:
        return ("text_delta", {"step": 1, "delta": "a"})
    if sym == 1:
        return ("text_delta", {"step": 2, "delta": "b"})
    return ("step", {"step": 1, "status": "running"})


async def _check_sse_cursors(
    bus: OutputEventBus, tk: str, base_seq: int, max_seq: int
) -> int:
    import nika.http_sse as sse_mod

    checked = 0
    orig_page = int(cast(Any, sse_mod)._SSE_REPLAY_PAGE_SIZE)
    try:
        for page_size in (1, 2, 3, 4):
            cast(Any, sse_mod)._SSE_REPLAY_PAGE_SIZE = page_size
            for after in range(base_seq, max_seq + 1, 2):
                for limit in (0, 1, 4, 6):
                    await _assert_one_cursor(bus, tk, after, limit)
                    checked += 1
    finally:
        cast(Any, sse_mod)._SSE_REPLAY_PAGE_SIZE = orig_page
    return checked


def _decode_sse_stream(chunks: list[bytes]) -> tuple[str, list[tuple[int, str]]]:
    """Return (concatenated text_delta string, non-delta (seq, kind) list)."""
    import json

    deltas: list[str] = []
    others: list[tuple[int, str]] = []
    for chunk in chunks:
        lines = chunk.decode("utf-8").splitlines()
        seq = int(lines[0][4:])
        data = json.loads(lines[1][6:])
        if data["kind"] == "text_delta":
            deltas.append(str(data["payload"]["delta"]))
        else:
            others.append((seq, data["kind"]))
    return "".join(deltas), others


async def _assert_one_cursor(
    bus: OutputEventBus, tk: str, after: int, limit: int
) -> None:
    """Compare paged replay against raw SQLite rows without _replay_since."""
    raw_rows = await bus._ledger._locked(
        lambda: bus._ledger._conn.execute(
            "SELECT seq, kind, payload_json FROM output_events "
            "WHERE thread_key = ? AND seq > ? ORDER BY seq ASC",
            (tk, after),
        ).fetchall()
    )
    consumed = raw_rows[:limit] if limit else raw_rows
    import json

    want_deltas = "".join(
        str(json.loads(r["payload_json"])["delta"])
        for r in consumed
        if r["kind"] == "text_delta"
    )
    want_others = [
        (int(r["seq"]), str(r["kind"]))
        for r in consumed
        if r["kind"] != "text_delta"
    ]
    state = _ReplayCursor(seq=after)
    got = [
        c
        async for c in _iter_replay_since(bus, tk, state=state, remaining=limit)
    ]
    got_deltas, got_others = _decode_sse_stream(got)
    assert got_deltas == want_deltas, (after, limit, got_deltas, want_deltas)
    assert got_others == want_others, (after, limit, got_others, want_others)
    expected_seq = int(consumed[-1]["seq"]) if consumed else after
    assert state.seq == expected_seq, (state.seq, expected_seq)
    assert state.scanned == len(consumed)
    seqs = [
        int(c.decode("utf-8").splitlines()[0][4:])
        for c in got
        if c.startswith(b"id: ")
    ]
    assert seqs == sorted(set(seqs))
    assert all(s > after for s in seqs)
    # Monotone resume: tail from state.seq must exactly match the remaining rows.
    tail_state = _ReplayCursor(seq=state.seq)
    tail = [
        c
        async for c in _iter_replay_since(
            bus, tk, state=tail_state, remaining=0
        )
    ]
    rest = raw_rows[len(consumed) :]
    rest_deltas, rest_others = _decode_sse_stream(tail)
    assert rest_deltas == "".join(
        str(json.loads(r["payload_json"])["delta"])
        for r in rest
        if r["kind"] == "text_delta"
    )
    assert rest_others == [
        (int(r["seq"]), str(r["kind"]))
        for r in rest
        if r["kind"] != "text_delta"
    ]


def _random_tool_segment(
    rng: random.Random,
) -> tuple[
    list[tuple[Any, dict[str, Any]]], list[tuple[str, int, int, str, str]]
]:
    step = rng.randint(1, 3)
    index = rng.randint(0, 1)
    name = rng.choice(("read", "write", "bash"))
    text = "".join(rng.choice('ab{}":, \n') for _ in range(rng.randint(1, 600)))
    items: list[tuple[Any, dict[str, Any]]] = []
    pos = 0
    while pos < len(text):
        n = rng.randint(1, 90)
        items.append(
            (
                "step",
                {
                    "step": step,
                    "channel": "tool_call",
                    "index": index,
                    "name": name if pos == 0 else "",
                    "args_delta": text[pos : pos + n],
                },
            )
        )
        pos += n
    barrier = rng.choice(("retry", "next_step", "text", "settled"))
    if barrier == "retry":
        items.append(("step", {"step": step, "status": "retry", "attempt": 2}))
    elif barrier == "next_step":
        items.append(("step", {"step": step + 1, "status": "running"}))
    elif barrier == "text":
        items.append(("text_delta", {"step": step, "delta": "hello"}))
    else:
        items.append(
            ("step", {"step": step, "tools": [{"index": index, "name": name}]})
        )
    return items, [
        ("tool", step, index, name, text),
        ("barrier", step, -1, "", ""),
    ]


def _collect_tool_runs(
    compacted: list[tuple[Any, Any]],
) -> list[tuple[str, int, int, str, str]]:
    got: list[tuple[str, int, int, str, str]] = []
    run_ev_count = 0
    prev_stream: tuple[Any, ...] | None = None
    for kind, p in compacted:
        if kind != "step" or p.get("channel") != "tool_call":
            run_ev_count = 0
            prev_stream = None
            got.append(("barrier", int(p.get("step") or 0), -1, "", ""))
            continue
        assert len(str(p["args_delta"]).encode("utf-8")) <= _DELTA_BYTES_MAX
        stream = ("tool", p["step"], p["index"])
        if prev_stream == stream:
            run_ev_count += 1
            assert run_ev_count <= _DELTA_BATCH_MAX
            t0, s0, i0, _n0, a0 = got[-1]
            got[-1] = (t0, s0, i0, str(p["name"]), a0 + str(p["args_delta"]))
        else:
            run_ev_count = 1
            got.append(
                (
                    "tool",
                    int(p["step"]),
                    int(p["index"]),
                    str(p["name"]),
                    str(p["args_delta"]),
                )
            )
        prev_stream = stream
    return got


async def _collide_timestamps(ledger: NikaLedger, tk: str) -> None:
    def _upd(conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE tasks SET created_at = "
            "printf('2026-05-01T00:%04d+00:00', rowid / 4) "
            "WHERE thread_key = ?",
            (tk,),
        )

    await ledger._run_write(_upd)


async def _seed_settled_turns(
    ledger: NikaLedger, tk: str, case: int, n: int
) -> list[str]:
    ids: list[str] = []
    for i in range(n):
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                f"ev_{case}_{i}",
                "web",
                tk,
                f"q{i}",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        ids.append(dec.task.task_id)
        await ledger.settle_delivered(
            dec.task.task_id, f"fm_{case}_{i}", "done"
        )
    return ids


async def _compare_page(
    ledger: NikaLedger, tk: str, limit: int, cursor: str
) -> tuple[list[str], bool]:
    def _read_pair(conn: Any, _s: int) -> tuple[Any, Any]:
        py_tasks = list(
            ledger._read_tasks_sync(
                conn,
                "SELECT * FROM tasks WHERE thread_key = ? "
                "ORDER BY created_at ASC, rowid ASC",
                (tk,),
            )
        )
        return (
            paginate_turn_window_sql(
                conn, tk, turn_limit=limit, before_turn=cursor
            ),
            select_turn_window(py_tasks, turn_limit=limit, before_turn=cursor),
        )

    _, (win, all_py) = await ledger.read_snapshot_locked(_read_pair)
    kept, _total, has_more = win.kept, win.total, win.has_more
    py_kept, _pt, py_more = all_py
    ids = [t.task_id for t in kept]
    assert ids == [t.task_id for t in py_kept]
    assert has_more == py_more
    if limit > 0 and has_more:
        assert len(ids) <= limit
    return ids, has_more


async def test_sse_paged_replay_matches_buffered_on_exhaustive_small_streams(
    tmp_path: Path,
) -> None:
    """Exhaustively enumerate 3^6 streams across page sizes 1..4 and cursors."""
    ledger = NikaLedger(tmp_path / "prop_sse.db")
    bus = OutputEventBus(ledger)
    tk = "web:prop_sse"
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_p", "web", tk, "p", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        checked = 0
        for alphabet_seq in itertools.product((0, 1, 2), repeat=6):
            await ledger._run_write(
                lambda c: c.execute("DELETE FROM output_events")
            )
            await ledger.append_output_events_batch(
                thread_key=tk,
                task_id=tid,
                session_id="s",
                specialist="main",
                items=[_sym_item(sym) for sym in alphabet_seq],
            )
            max_seq = await ledger._read_fast(
                lambda c: c.execute(
                    "SELECT MAX(seq) FROM output_events"
                ).fetchone()[0]
            )
            checked += await _check_sse_cursors(bus, tk, max_seq - 6, max_seq)
        assert checked > 2000
    finally:
        await ledger.close()


def test_tool_arg_compaction_property_byte_lossless_and_bounded() -> None:
    """Randomized interleaved streams: per-(step, index) byte-exact, bounded,
    and never crossing barrier events."""
    rng = random.Random(20261213)
    for _ in range(120):
        items: list[tuple[Any, dict[str, Any]]] = []
        segments: list[dict[tuple[int, int], list[str]]] = []
        barrier_count = 0
        for _seg in range(rng.randint(1, 12)):
            seg_raw, _seg_runs = _random_tool_segment(rng)
            seg_items: list[tuple[Any, Any]] = list(seg_raw)
            if rng.random() < 0.5:
                # Interleave a parallel tool call inside the same step.
                frags = [it for it in seg_items[:-1] if it[1].get("channel") == "tool_call"]
                if frags:
                    step = int(frags[0][1]["step"])
                    other: list[tuple[Any, dict[str, Any]]] = [
                        (
                            "step",
                            {
                                "channel": "tool_call",
                                "step": step,
                                "index": 7,
                                "name": "grep",
                                "args_delta": "Z",
                            },
                        )
                        for _ in frags
                    ]
                    interleaved: list[tuple[Any, Any]] = []
                    for f0, f1 in zip(frags, other, strict=True):
                        interleaved.extend((f0, f1))
                    seg_items = interleaved + [seg_items[-1]]
            items.extend(seg_items)
            seg_map: dict[tuple[int, int], list[str]] = {}
            for k, p in seg_items:
                if k == "step" and p.get("channel") == "tool_call":
                    seg_map.setdefault((int(p["step"]), int(p["index"])), []).append(
                        str(p["args_delta"])
                    )
                else:
                    barrier_count += 1
            segments.append(seg_map)

        compacted = _compact_tool_arg_items(items)
        got_runs = _collect_tool_runs(compacted)
        assert sum(1 for r in got_runs if r[0] == "barrier") == barrier_count
        # Verify segment bounds and per-segment per-(step, index) byte equality.
        out_segments: list[dict[tuple[int, int], str]] = []
        current: dict[tuple[int, int], str] = {}
        for k, p in compacted:
            if k != "step" or p.get("channel") != "tool_call":
                out_segments.append(current)
                current = {}
                continue
            assert len(str(p["args_delta"]).encode("utf-8")) <= _DELTA_BYTES_MAX
            key = (int(p["step"]), int(p["index"]))
            assert key not in current, (
                f"same (step,index) split across non-adjacent segments: {key}"
            )
            current[key] = str(p["args_delta"])
        out_segments.append(current)
        if out_segments and not out_segments[-1]:
            out_segments.pop()
        assert len(out_segments) == len(segments)
        for got_seg, want_seg in zip(out_segments, segments, strict=True):
            assert got_seg == {k: "".join(v) for k, v in want_seg.items()}


async def test_history_sql_window_matches_python_and_paginates_without_gaps(
    tmp_path: Path,
) -> None:
    rng = random.Random(42)
    ledger = NikaLedger(tmp_path / "prop_hist.db")
    try:
        for case in range(15):
            case_tk = f"web:prop_hist_{case}"
            n = rng.randint(0, 140)
            expected_ids = await _seed_settled_turns(ledger, case_tk, case, n)
            await _collide_timestamps(ledger, case_tk)
            limit = rng.choice((1, 7, 40))
            collected: list[str] = []
            cursor = ""
            for _hop in range(n + 5):
                ids, has_more = await _compare_page(
                    ledger, case_tk, limit, cursor
                )
                collected = ids + collected
                if not has_more:
                    break
                cursor = ids[0]
            assert collected == expected_ids, (
                f"case {case}: n={n} limit={limit}"
            )
    finally:
        await ledger.close()
