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
from nika.http_sse import _iter_replay_since, _replay_since, _ReplayCursor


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


async def _assert_one_cursor(
    bus: OutputEventBus, tk: str, after: int, limit: int
) -> None:
    want, want_cur, want_scanned = await _replay_since(
        bus, tk, after_seq=after, remaining=limit
    )
    state = _ReplayCursor(seq=after)
    got = [
        c
        async for c in _iter_replay_since(bus, tk, state=state, remaining=limit)
    ]
    assert got == want
    assert (state.seq, state.scanned) == (want_cur, want_scanned)
    seqs = [int(c.split(b"\n", 1)[0][4:]) for c in got if c.startswith(b"id: ")]
    assert seqs == sorted(set(seqs))
    assert all(s > after for s in seqs)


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
    """Randomized fragment streams: byte-identical per run, barrier-safe."""
    rng = random.Random(20261213)
    for _ in range(120):
        items: list[tuple[Any, dict[str, Any]]] = []
        expected_runs: list[tuple[str, int, int, str, str]] = []
        for _seg in range(rng.randint(1, 12)):
            seg_items, seg_runs = _random_tool_segment(rng)
            items.extend(seg_items)
            expected_runs.extend(seg_runs)
        compacted = _compact_tool_arg_items(items)
        got_runs = _collect_tool_runs(compacted)
        tool_out = [r for r in got_runs if r[0] == "tool"]
        tool_in = [r for r in expected_runs if r[0] == "tool"]
        assert tool_out == tool_in
        raw_in = "".join(
            str(p["args_delta"])
            for k, p in items
            if k == "step" and p.get("channel") == "tool_call"
        )
        raw_out = "".join(
            str(p["args_delta"])
            for k, p in compacted
            if k == "step" and p.get("channel") == "tool_call"
        )
        assert raw_out == raw_in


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
