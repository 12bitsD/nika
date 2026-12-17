"""Wave 3 (#131): pagination cursor monotonicity, tool shard attempt, bridge BFS."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from typing import Any

from nextloop import PreviewEvent, PreviewKind

from nika.runtime.events import UnifiedPreviewBridge
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def _turn(tid: str, seq: int) -> dict[str, Any]:
    return {
        "task_id": tid,
        "kind": "ingress",
        "specialist": "main",
        "session_id": "s1",
        "status": "done",
        "prompt": f"q-{tid}",
        "first_seq": seq,
        "last_seq": seq,
    }


def test_pagination_cursor_preserved_across_incremental_sse_backfill() -> None:
    turns_json = [_turn(f"t{i}", i) for i in (1, 2, 41, 42, 81, 82, 83)]
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        (async () => {{
          const all = {turns_json!r};
          const byId = (id) => all.find((t) => t.task_id === id);
          const feed = makeFeedView(FeedView, {{ currentThread: () => 'web:a' }});
          const noop = () => {{}};

          // 1) Fresh full open at latest window (t81..t83).
          feed.applyHistory([byId('t81'), byId('t82'), byId('t83')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't81', onLoadEarlier: noop,
          }});
          const initialCursor = feed.nextBeforeTurn;

          // 2) User pages back once to t41.
          feed.applyHistory([byId('t41'), byId('t42')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't41', onLoadEarlier: noop,
            preserveScroll: true, historicalOnly: true,
          }});
          const pagedCursor = feed.nextBeforeTurn;

          // 3) Live SSE activity backfills the latest window (t81..t83).
          feed.applyHistory([byId('t81'), byId('t82'), byId('t83')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't81', onLoadEarlier: noop,
            preserveScroll: true, historicalOnly: true, backfillOpen: true,
          }});
          const afterBackfillCursor = feed.nextBeforeTurn;

          // 4) User pages to the very top (has_more=false).
          feed.applyHistory([byId('t1'), byId('t2')], [], {{
            hasMoreTurns: false, nextBeforeTurn: '', onLoadEarlier: noop,
            preserveScroll: true, historicalOnly: true,
          }});
          const atTopButtonGone = !feed.loadMoreBtn;

          // 5) Another SSE backfill arrives while at the top.
          feed.applyHistory([byId('t81'), byId('t82'), byId('t83')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't81', onLoadEarlier: noop,
            preserveScroll: true, historicalOnly: true, backfillOpen: true,
          }});
          const topButtonStillGone = !feed.loadMoreBtn;
          const topCursorStillEmpty = feed.nextBeforeTurn === '';

          process.stdout.write(JSON.stringify({{
            initialCursor, pagedCursor, afterBackfillCursor,
            atTopButtonGone, topButtonStillGone, topCursorStillEmpty,
          }}));
        }})();
        """
    )
    assert out["initialCursor"] == "t81", out
    assert out["pagedCursor"] == "t41", out
    assert out["afterBackfillCursor"] == "t41", out
    assert out["atTopButtonGone"] is True, out
    assert out["topButtonStillGone"] is True, out
    assert out["topCursorStillEmpty"] is True, out


class _GatedBus:
    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def emit(
        self, *, kind: str, payload: dict[str, Any], **_kw: Any
    ) -> None:
        await self.gate.wait()
        self.events.append((kind, payload))

    async def emit_batch(self, *, items: list[Any], **_kw: Any) -> None:
        await self.gate.wait()
        self.events.extend(items)


_SEQ = [0]
_STEP = [1]


def _ev(**kw: Any) -> PreviewEvent:
    _SEQ[0] += 1
    return PreviewEvent(stream_id="st1", seq=_SEQ[0], session_id="s1", **kw)


def _pub_delta(b: UnifiedPreviewBridge, n: int = 8) -> None:
    for _ in range(n):
        b.publish(
            _ev(
                kind=PreviewKind.DELTA,
                turn=1,
                step=1,
                attempt=1,
                delta={"channel": "content", "delta": "x"},
            )
        )


def _pub_tools(
    b: UnifiedPreviewBridge, n: int = 4, *, attempt: int = 1
) -> None:
    _STEP[0] += 1
    st = _STEP[0]
    for i in range(n):
        nm0 = "re" if i == 0 else ("ad" if i == 1 else "")
        b.publish(
            _ev(
                kind=PreviewKind.DELTA,
                turn=1,
                step=st,
                attempt=attempt,
                delta={
                    "channel": "tool_call",
                    "index": 0,
                    "name_delta": nm0,
                    "arguments_delta": '{"a":1}',
                },
            )
        )
        b.publish(
            _ev(
                kind=PreviewKind.DELTA,
                turn=1,
                step=st,
                attempt=attempt,
                delta={
                    "channel": "tool_call",
                    "index": 1,
                    "name_delta": "grep" if i == 0 else "",
                    "arguments_delta": '{"q":"z"}',
                },
            )
        )


async def test_tool_call_stream_shards_carry_attempt() -> None:
    bus = _GatedBus()
    bus.gate.set()
    b = UnifiedPreviewBridge(
        bus=bus,  # type: ignore[arg-type]
        thread_key="web:t",
        task_id="t1",
        session_id="s1",
        specialist="main",
        store=None,
    )
    b.publish(
        _ev(
            kind=PreviewKind.DELTA,
            turn=1,
            step=2,
            attempt=3,
            delta={
                "channel": "tool_call",
                "index": 0,
                "name_delta": "bash",
                "arguments_delta": "{}",
            },
        )
    )
    await asyncio.wait_for(b.flush(), timeout=5.0)
    shards = [
        p
        for k, p in bus.events
        if k == "step" and p.get("channel") == "tool_call"
    ]
    assert shards, bus.events
    assert all(p.get("attempt") == 3 for p in shards), shards


async def _run_sched(sched: list[str]) -> tuple[str, str | None, int]:
    bus = _GatedBus()
    b = UnifiedPreviewBridge(
        bus=bus,  # type: ignore[arg-type]
        thread_key="web:t",
        task_id="t1",
        session_id="s1",
        specialist="main",
        store=None,
    )
    b._queue = asyncio.Queue(maxsize=2)
    max_ov = 0
    for op in sched:
        if op == "delta":
            _pub_delta(b)
        elif op == "tools":
            _pub_tools(b)
        elif op == "open":
            bus.gate.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        elif op == "close":
            bus.gate.clear()
            await asyncio.sleep(0)
        max_ov = max(max_ov, len(b._overflow_items))
    bus.gate.set()
    await asyncio.wait_for(b.flush(), timeout=5.0)

    exp_text = "x" * (8 * sched.count("delta"))
    got_text = "".join(
        p.get("delta", "") for k, p in bus.events if k == "text_delta"
    )
    n_calls = 4 * sched.count("tools")
    shards = [
        p
        for k, p in bus.events
        if k == "step" and p.get("channel") == "tool_call"
    ]
    t0_args = "".join(
        p.get("args_delta", "") for p in shards if p.get("index") == 0
    )
    t1_args = "".join(
        p.get("args_delta", "") for p in shards if p.get("index") == 1
    )
    t0_names = [p.get("name", "") for p in shards if p.get("index") == 0]
    t1_names = [p.get("name", "") for p in shards if p.get("index") == 1]
    err = None
    if got_text != exp_text:
        err = f"text len {len(got_text)} != {len(exp_text)}"
    elif t0_args != '{"a":1}' * n_calls or t1_args != '{"q":"z"}' * n_calls:
        err = f"args mismatch t0={len(t0_args)} t1={len(t1_args)}"
    elif n_calls and (t0_names[-1] != "read" or t1_names[-1] != "grep"):
        err = f"names mismatch t0={t0_names} t1={t1_names}"
    elif n_calls and any(p.get("attempt") != 1 for p in shards):
        err = f"tool shard missing attempt: {shards[:2]}"
    sig = repr(
        [
            (
                k,
                p.get("delta") or p.get("args_delta") or p.get("status"),
                p.get("index"),
            )
            for k, p in bus.events
        ]
    )
    return sig, err, max_ov


async def test_bridge_overflow_drain_close_exhaustive_bfs() -> None:
    seen: set[str] = set()
    queue: deque[list[str]] = deque([["delta"], ["tools"]])
    violations: dict[str, str] = {}
    states = 0
    edges = 0
    max_overflow_seen = 0
    max_depth = 4
    while queue:
        sched = queue.popleft()
        sig, err, max_ov = await _run_sched(sched)
        max_overflow_seen = max(max_overflow_seen, max_ov)
        if sig in seen:
            continue
        seen.add(sig)
        states += 1
        if err:
            violations.setdefault(err, " -> ".join(sched))
        if len(sched) >= max_depth:
            continue
        for nxt in ("delta", "tools", "open", "close"):
            if nxt in ("close", "open") and sched[-1] == nxt:
                continue
            edges += 1
            queue.append([*sched, nxt])

    assert violations == {}, violations
    assert max_overflow_seen > 0, "BFS never forced queue overflow compaction"
    assert states >= 20 and edges >= 40, (states, edges)


def test_pagination_cursor_preserved_when_backfill_turn_aliases_cursor() -> None:
    """Approval-resume sibling turns and eventless cancelled turns must not reset the upward cursor."""
    turns_json = [
        _turn("t1", 1),
        _turn("t41", 41),
        {**_turn("t81", 81), "session_id": "s_resume"},
        {
            **_turn("t82", 82),
            "session_id": "s_resume",
            "prompt": "[Decision from web: 已批准，继续执行]",
        },
        {
            **_turn("t83", 83),
            "session_id": "s_cancel",
            "status": "failed",
            "first_seq": None,
            "last_seq": None,
        },
    ]
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        (async () => {{
          const all = {json.dumps(turns_json)};
          const byId = (id) => all.find((t) => t.task_id === id);
          const feed = makeFeedView(FeedView, {{ currentThread: () => 'web:b' }});
          const noop = () => {{}};

          // Scenario A: approval-resume turns t81/t82 alias one TurnView. After a new
          // turn arrives, the latest window shifts to [t82, t83] with cursor t82,
          // which aliases the current cursor t81 (firstSeq 81 > 81 is false).
          feed.applyHistory([byId('t81'), byId('t82')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't81', onLoadEarlier: noop,
          }});
          feed.applyHistory([byId('t82'), byId('t83')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't82', onLoadEarlier: noop,
            preserveScroll: true, historicalOnly: true, backfillOpen: true,
          }});
          const afterResumeBackfill = feed.nextBeforeTurn;

          // Scenario B: cursor points at an eventless cancelled turn (firstSeq=Infinity);
          // no incoming turn can ever have firstSeq > Infinity, so a shifted window
          // pushes the cursor forward from t83 to t81.
          const feed2 = makeFeedView(FeedView, {{ currentThread: () => 'web:c' }});
          feed2.applyHistory([byId('t83'), byId('t81')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't83', onLoadEarlier: noop,
          }});
          feed2.applyHistory([byId('t81'), byId('t82')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't81', onLoadEarlier: noop,
            preserveScroll: true, historicalOnly: true, backfillOpen: true,
          }});
          const afterEventlessBackfill = feed2.nextBeforeTurn;

          process.stdout.write(JSON.stringify({{ afterResumeBackfill, afterEventlessBackfill }}));
        }})();
        """
    )
    assert out["afterResumeBackfill"] == "t81", out
    assert out["afterEventlessBackfill"] == "t83", out


def test_reconcile_history_does_not_resurrect_load_earlier_at_top() -> None:
    """Background reconcileHistory after paging to the top must not flash the load-earlier button."""
    turns_json = [_turn(f"t{i}", i) for i in (1, 2, 81, 82)]
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        (async () => {{
          const all = {json.dumps(turns_json)};
          const byId = (id) => all.find((t) => t.task_id === id);
          const feed = makeFeedView(FeedView, {{ currentThread: () => 'web:rec' }});
          const noop = () => {{}};
          feed.applyHistory([byId('t81'), byId('t82')], [], {{
            hasMoreTurns: true, nextBeforeTurn: 't81', onLoadEarlier: noop,
          }});
          feed.applyHistory([byId('t1'), byId('t2')], [], {{
            hasMoreTurns: false, nextBeforeTurn: '', onLoadEarlier: noop,
            preserveScroll: true, historicalOnly: true,
          }});
          const atTopBefore = !feed.loadMoreBtn;
          feed.reconcileHistory({{
            turns: [byId('t81'), byId('t82')], events: [], has_more_turns: true,
          }}, {{ onLoadEarlier: noop }});
          const atTopAfterReconcile = !feed.loadMoreBtn;
          process.stdout.write(JSON.stringify({{ atTopBefore, atTopAfterReconcile }}));
        }})();
        """
    )
    assert out["atTopBefore"] is True, out
    assert out["atTopAfterReconcile"] is True, out
