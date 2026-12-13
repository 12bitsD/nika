#!/usr/bin/env python3
"""Synthetic before/after benchmark for PR3: tool-arg streaming, history
pagination, and SSE reconnect. Uses temporary SQLite + ASGI only (no network,
no real data). Run: .venv/bin/python scripts/bench_event_stream_history.py
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

import httpx
from nextloop import PreviewEvent, PreviewKind

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from nika.auth import SingleUserAuth  # noqa: E402
from nika.contracts import (  # noqa: E402
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
)
from nika.db import NikaLedger  # noqa: E402
from nika.events import OutputEventBus, UnifiedPreviewBridge  # noqa: E402
from nika.feishu import FeishuAdapter  # noqa: E402
from nika.http_app import HttpDaemonDeps, create_http_app  # noqa: E402


def _make_app(ledger: NikaLedger, bus: OutputEventBus) -> Any:
    auth = SingleUserAuth.from_plaintext("pw")
    sched = type("_S", (), {"_deps": type("_D", (), {"packs": {}})()})()
    adapter = FeishuAdapter(scheduler=sched, allowlist=frozenset())
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=adapter,
            pocket_adapter=None,
            feishu_verification_token="",
            auth=auth,
            ledger=ledger,
            event_bus=bus,
            model_router=None,
        )
    )


async def bench_tool_args(work: Path) -> dict[str, Any]:
    ledger = NikaLedger(work / "tool_args.db")
    write_txs = 0
    real_run_write = ledger._run_write

    async def counted_write(fn: Any) -> Any:
        nonlocal write_txs
        write_txs += 1
        return await real_run_write(fn)

    ledger._run_write = counted_write
    bus = OutputEventBus(ledger)
    sse_frames = 0
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_bench_tool",
                "web",
                "web:bench_tool",
                "write files",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        task = dec.task
        write_txs = 0
        bridge = UnifiedPreviewBridge(
            bus=bus,
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="coder",
        )
        expected_args: list[str] = []
        async with bus.subscribe(task.thread_key) as q:
            t0 = time.perf_counter()
            for call_idx in range(40):
                args = json.dumps(
                    {
                        "path": f"src/mod_{call_idx}.py",
                        "content": "x = 1\n" * 300,
                    }
                )
                expected_args.append(args)
                bridge.publish(
                    PreviewEvent(
                        stream_id="s1",
                        seq=call_idx * 200 + 1,
                        session_id=task.session_id,
                        turn=1,
                        step=1,
                        attempt=1,
                        kind=PreviewKind.ATTEMPT_STARTED,
                    )
                )
                chunk = 12
                for off in range(0, len(args), chunk):
                    part = args[off : off + chunk]
                    bridge.publish(
                        PreviewEvent(
                            stream_id="s1",
                            seq=call_idx * 200 + 2 + off,
                            session_id=task.session_id,
                            turn=1,
                            step=1,
                            attempt=1,
                            kind=PreviewKind.DELTA,
                            delta={
                                "channel": "tool_call",
                                "index": 0,
                                "name_delta": "write" if off == 0 else "",
                                "arguments_delta": part,
                            },
                        )
                    )
            await bridge.flush()
            elapsed_ms = (time.perf_counter() - t0) * 1000
            while not q.empty():
                q.get_nowait()
                sse_frames += 1
        rows = await ledger.list_output_events(task.thread_key, limit=100000)
        rebuilt: dict[tuple[int, int], list[str]] = {}
        names: dict[tuple[int, int], str] = {}
        for r in rows:
            if r.kind == "step" and r.payload.get("channel") == "tool_call":
                key = (int(r.payload["step"]), int(r.payload["index"]))
                rebuilt.setdefault(key, []).append(
                    str(r.payload.get("args_delta", ""))
                )
                if r.payload.get("name") and key not in names:
                    names[key] = str(r.payload["name"])
        reconstructed = ["".join(v) for _k, v in sorted(rebuilt.items())]
        # All 40 calls are in step 1 index 0; concatenate all args_delta in seq order
        all_args = "".join(
            str(r.payload.get("args_delta", ""))
            for r in rows
            if r.kind == "step" and r.payload.get("channel") == "tool_call"
        )
        return {
            "calls": 40,
            "input_fragments": sum(
                (len(a) + 11) // 12 for a in expected_args
            ),
            "write_txs": write_txs,
            "persisted_events": len(rows),
            "sse_frames": sse_frames,
            "elapsed_ms": round(elapsed_ms, 2),
            "args_byte_equal": all_args == "".join(expected_args),
            "first_names_preserved": names.get((1, 0)) == "write",
        }
    finally:
        await ledger.close()


async def bench_history(work: Path, turns: int) -> dict[str, Any]:
    ledger = NikaLedger(work / "history.db")
    bus = OutputEventBus(ledger)
    try:
        tk = "web:bench_hist"
        turn_ids: list[str] = []
        for t in range(turns):
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    f"ev_h_{t}",
                    "web",
                    tk,
                    f"question number {t} with some realistic prompt text",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            tid = dec.task.task_id
            turn_ids.append(tid)
            items: list[tuple[Any, dict[str, Any]]] = [
                ("task_started", {"kind": "ingress", "prompt": f"q{t}"}),
                ("step", {"step": 1, "status": "running"}),
                (
                    "step",
                    {
                        "step": 1,
                        "tools": [
                            {
                                "index": 0,
                                "name": "read",
                                "args_summary": "README.md",
                                "done": True,
                                "is_error": False,
                            }
                        ],
                    },
                ),
                ("final", {"text": f"answer {t} " + "lorem ipsum " * 20}),
            ]
            await ledger.append_output_events_batch(
                thread_key=tk,
                task_id=tid,
                session_id="sess_main",
                specialist="main",
                items=items,
            )
            await ledger.settle_delivered(tid, f"fm_{t}", "done")
        app = _make_app(ledger, bus)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            t0 = time.perf_counter()
            r_init = await client.get(f"/api/threads/{tk}/history")
            init_ms = (time.perf_counter() - t0) * 1000
            init_body = r_init.json()
            oldest = init_body["turns"][0]["task_id"]
            # Match the exact frontend URL in static/thread_nav.js loadEarlier:
            nav_src = (REPO_ROOT / "src/nika/static/thread_nav.js").read_text()
            frontend_limit = (
                "0" if "/history?turn_limit=0&before_turn=" in nav_src else "40"
            )
            t1 = time.perf_counter()
            r_prev = await client.get(
                f"/api/threads/{tk}/history"
                f"?turn_limit={frontend_limit}&before_turn={oldest}"
            )
            prev_ms = (time.perf_counter() - t1) * 1000
            prev_body = r_prev.json()
            return {
                "total_turns": turns,
                "frontend_load_earlier_limit": frontend_limit,
                "initial_page_turns": len(init_body["turns"]),
                "initial_page_ms": round(init_ms, 2),
                "initial_page_bytes": len(r_init.content),
                "earlier_page_turns": len(prev_body["turns"]),
                "earlier_page_ms": round(prev_ms, 2),
                "earlier_page_bytes": len(r_prev.content),
                "earlier_has_more": prev_body.get("has_more_turns"),
            }
    finally:
        await ledger.close()


async def bench_sse_reconnect(work: Path, backlog: int) -> dict[str, Any]:
    ledger = NikaLedger(work / "sse.db")
    bus = OutputEventBus(ledger)
    try:
        tk = "web:bench_sse"
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_s",
                "web",
                tk,
                "long run",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        batch: list[tuple[Any, dict[str, Any]]] = []
        for i in range(backlog):
            if i % 50 == 49:
                batch.append(
                    ("step", {"step": i // 50 + 1, "status": "running"})
                )
            else:
                batch.append(("text_delta", {"step": i // 50 + 1, "delta": "tok "}))
            if len(batch) >= 500:
                await ledger.append_output_events_batch(
                    thread_key=tk,
                    task_id=tid,
                    session_id="sess_main",
                    specialist="main",
                    items=batch,
                )
                batch.clear()
        if batch:
            await ledger.append_output_events_batch(
                thread_key=tk,
                task_id=tid,
                session_id="sess_main",
                specialist="main",
                items=batch,
            )
        from nika.http_sse import _format_sse_event, _sse_event_stream

        class _Req:
            async def is_disconnected(self) -> bool:
                return False

        # Measure with max_events=backlog so the stream terminates deterministically.
        tracemalloc.start()
        t0 = time.perf_counter()
        first_frame_ms: float | None = None
        frames = 0
        digest = hashlib.sha256()
        last_seq = 0
        monotonic = True
        async for chunk in _sse_event_stream(
            bus,
            _Req(),  # type: ignore[arg-type]
            tk,
            after_seq=0,
            max_events=backlog,
        ):
            if chunk.startswith(b"id: "):
                if first_frame_ms is None:
                    first_frame_ms = (time.perf_counter() - t0) * 1000
                frames += 1
                seq = int(chunk.split(b"\n", 1)[0][4:])
                if seq <= last_seq:
                    monotonic = False
                last_seq = seq
                digest.update(chunk)
        total_ms = (time.perf_counter() - t0) * 1000
        _cur, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        del _format_sse_event
        return {
            "backlog_events": backlog,
            "first_useful_frame_ms": round(first_frame_ms or 0.0, 2),
            "total_replay_ms": round(total_ms, 2),
            "peak_tracemalloc_kib": round(peak_bytes / 1024, 1),
            "sse_frames": frames,
            "cursor_monotonic": monotonic,
            "last_seq": last_seq,
            "sha256": digest.hexdigest()[:16],
        }
    finally:
        await ledger.close()


async def _run_all(turns: int, backlog: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="np3_bench_") as td:
        work = Path(td)
        return {
            "tool_args": await bench_tool_args(work),
            "history": await bench_history(work, turns),
            "sse_reconnect": await bench_sse_reconnect(work, backlog),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--turns", type=int, default=1200)
    parser.add_argument("--backlog", type=int, default=20000)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    result = asyncio.run(_run_all(args.turns, args.backlog))
    text = json.dumps(result, indent=2, ensure_ascii=False)
    print(text)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
