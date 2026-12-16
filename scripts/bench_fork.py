#!/usr/bin/env python3
"""Benchmark Phase 1 (snapshot+compact) and Phase 2 (write-lock) fork latency.

Usage:
    PYTHONPATH=src python scripts/bench_fork.py \
        [--output-events 50000] [--session-events 2000] [--turns 40] [--runs 15]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from nextloop import (
    EventType,
    Message,
    SQLiteEventStore,
    new_id,
)
from nextloop.events.codec import message_to_data

from nika.runtime.fork_ops import commit_fork, prepare_fork
from nika.storage.db import NikaLedger


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))
    return ordered[idx]


def _summary(values: list[float]) -> dict[str, float]:
    return {
        "median_ms": round(statistics.median(values), 2),
        "p95_ms": round(_pct(values, 0.95), 2),
        "max_ms": round(max(values), 2),
        "min_ms": round(min(values), 2),
    }


async def _seed(
    db_path: Path, *, turns: int, output_events: int, session_events: int
) -> str:
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    tk = "web:bench"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA synchronous=OFF")
    now = "2026-01-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO threads(thread_key, source, workspace, updated_at, "
        "focus_specialist, custom_title) VALUES (?, 'web', '/tmp', ?, 'main', ?)",
        (tk, now, "基准大线程"),
    )
    sid_main = new_id("sess")
    per_turn = max(1, output_events // turns)
    out_rows: list[tuple[Any, ...]] = []
    sess_rows: list[tuple[Any, ...]] = []
    seq_out = 0
    seq_sess = 0
    for t in range(1, turns + 1):
        tid = new_id("task")
        input_id = f"ev_bench_{t}"
        prompt = f"第{t}轮基准问题：请分析这段日志。"
        conn.execute(
            "INSERT INTO tasks(task_id, session_id, origin_event_id, thread_key, "
            "kind, specialist, depth, status, prompt, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'ingress', 'main', 0, 'done', ?, ?, ?)",
            (tid, sid_main, input_id, tk, prompt, now, now),
        )
        # Mirror production replay logs: many overwritten streaming frames
        # per step (tool-argument deltas + token deltas) and one final body.
        steps_per_turn = 3
        frames_per_step = max(4, per_turn // steps_per_turn)
        for s in range(1, steps_per_turn + 1):
            for f in range(frames_per_step - 1):
                if f % 2 == 0:
                    kind = "step"
                    payload = {
                        "step": s, "channel": "tool_call", "index": 0,
                        "delta": "x" * 24,
                    }
                else:
                    kind = "text_delta"
                    payload = {"step": s, "delta": f"tok-{t}-{s}-{f} "}
                seq_out += 1
                out_rows.append(
                    (seq_out, tk, tid, sid_main, "main", kind, json.dumps(payload), now)
                )
            seq_out += 1
            out_rows.append(
                (seq_out, tk, tid, sid_main, "main", "step",
                 json.dumps({"step": s, "status": "done"}), now)
            )
        seq_out += 1
        out_rows.append(
            (seq_out, tk, tid, sid_main, "main", "final", json.dumps({"text": f"回复{t}"}), now)
        )
        # Realistic per-turn session events (~10 events/turn) plus extra audit steps.
        drafts: list[tuple[str, str, int, dict[str, object]]] = [
            (EventType.INPUT_ACCEPTED.value, "none", 0, {"input_id": input_id, "content": prompt}),
            (EventType.TURN_START.value, "none", 0, {}),
            (EventType.USER_MESSAGE.value, "append", 1, {"input_id": input_id, "message": message_to_data(Message(role="user", content=prompt))}),
            (EventType.ASSISTANT_MESSAGE.value, "append", 1, {"message": message_to_data(Message(role="assistant", content=f"回复{t}"))}),
            (EventType.TURN_END.value, "none", 1, {"status": "succeeded"}),
        ]
        extra = max(0, session_events // turns - len(drafts))
        for k in range(extra):
            drafts.insert(
                -1,
                (EventType.STEP_END.value, "none", 1, {"status": "next_step", "idx": k}),
            )
        for etype, sop, step, payload in drafts:
            seq_sess += 1
            sess_rows.append(
                (
                    sid_main, seq_sess, t, step, 0, 1, new_id("evt"),
                    etype, sop, json.dumps(payload, ensure_ascii=False),
                    now, "1.1",
                )
            )
    conn.executemany(
        "INSERT INTO output_events(seq, thread_key, task_id, session_id, "
        "specialist, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        out_rows,
    )
    conn.executemany(
        "INSERT INTO session_events(session_id, seq, turn, step, attempt, "
        "writer_epoch, event_id, event_type, surface_op, payload_json, "
        "occurred_at, schema_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        sess_rows,
    )
    conn.execute("UPDATE threads SET last_output_seq = ? WHERE thread_key = ?", (seq_out, tk))
    conn.close()
    store.close()
    await ledger.close()
    return tk


async def _bench(args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="nika-fork-bench-") as tmp:
        db_path = Path(tmp) / "bench.db"
        tk = await _seed(
            db_path,
            turns=args.turns,
            output_events=args.output_events,
            session_events=args.session_events,
        )
        p1_ms: list[float] = []
        p2_ms: list[float] = []
        compacted_rows = 0
        session_rows = 0
        for i in range(args.runs):
            t0 = time.perf_counter()
            plan = await asyncio.to_thread(prepare_fork, db_path, tk)
            t1 = time.perf_counter()
            await asyncio.to_thread(
                commit_fork, db_path, plan, idempotency_key=f"bench-{i}"
            )
            t2 = time.perf_counter()
            p1_ms.append((t1 - t0) * 1000)
            p2_ms.append((t2 - t1) * 1000)
            compacted_rows = len(plan.output_rows)
            session_rows = len(plan.session_rows)
        return {
            "raw_output_events": args.output_events,
            "compacted_output_events": compacted_rows,
            "session_events": session_rows,
            "runs": args.runs,
            "phase1_prepare": _summary(p1_ms),
            "phase2_write_lock_commit": _summary(p2_ms),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-events", type=int, default=50_000)
    parser.add_argument("--session-events", type=int, default=2_000)
    parser.add_argument("--turns", type=int, default=40)
    parser.add_argument("--runs", type=int, default=15)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(_bench(args)), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
