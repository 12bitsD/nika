"""SSE replay / overflow / live text_delta coalescing contracts."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_sse import (
    _DELTA_COALESCE_MAX_BYTES,
    _replay_since,
    _sse_event_stream,
)


def _decode_frames(chunks: list[bytes]) -> list[tuple[int, dict[str, Any]]]:
    out: list[tuple[int, dict[str, Any]]] = []
    for block in b"".join(chunks).decode("utf-8").split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        lines = block.splitlines()
        id_line = next((line for line in lines if line.startswith("id: ")), "")
        data_line = next(
            (line for line in lines if line.startswith("data: ")), ""
        )
        if id_line and data_line:
            out.append((int(id_line[4:]), json.loads(data_line[6:])))
    return out


def _fake_request() -> Any:
    async def _not_disconnected() -> bool:
        return False

    return cast(Any, SimpleNamespace(is_disconnected=_not_disconnected))


async def _emit(
    bus: OutputEventBus,
    *,
    task_id: str = "t1",
    session_id: str = "s1",
    specialist: str = "main",
    kind: str = "text_delta",
    payload: dict[str, Any],
) -> int:
    ev = await bus.emit(
        thread_key="web:coal",
        task_id=task_id,
        session_id=session_id,
        specialist=specialist,
        kind=kind,  # type: ignore[arg-type]
        payload=payload,
    )
    return ev.seq


async def test_replay_coalesces_across_pages_and_preserves_first_ttft(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "coal.db")
    bus = OutputEventBus(ledger)
    try:
        expected: list[str] = []
        last_seq = 0
        for i in range(260):
            piece = f"[{i}]"
            expected.append(piece)
            payload: dict[str, Any] = {"step": 1, "delta": piece}
            if i == 0:
                payload["ttft_ms"] = 123.5
            last_seq = await _emit(bus, payload=payload)

        chunks, cursor, scanned = await _replay_since(
            bus, "web:coal", after_seq=0, remaining=0
        )
        frames = _decode_frames(chunks)
        assert cursor == last_seq
        assert scanned == 260
        assert len(frames) == 5
        assert frames[0][1]["payload"]["ttft_ms"] == 123.5
        assert all(f[1]["payload"]["step"] == 1 for f in frames)
        assert "".join(f[1]["payload"]["delta"] for f in frames) == "".join(
            expected
        )
        seqs = [f[0] for f in frames]
        assert seqs == [64, 128, 192, 256, last_seq]
        assert all(f[0] == f[1]["seq"] and f[1]["created_at"] for f in frames)
    finally:
        await ledger.close()


async def test_replay_hard_barriers_keep_order_and_isolate_streams(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "barriers.db")
    bus = OutputEventBus(ledger)
    try:
        s1 = await _emit(bus, payload={"step": 1, "delta": "A1"})
        s2 = await _emit(bus, payload={"step": 1, "delta": "A2"})
        # Different task_id -> hard barrier.
        s3 = await _emit(bus, task_id="d2", payload={"step": 1, "delta": "B1"})
        # Different specialist -> hard barrier.
        s4 = await _emit(
            bus, specialist="coder", payload={"step": 1, "delta": "C1"}
        )
        # Different session_id -> hard barrier.
        s5 = await _emit(
            bus, session_id="s2", payload={"step": 1, "delta": "D1"}
        )
        # Different channel -> hard barrier.
        s6 = await _emit(
            bus,
            payload={"step": 1, "channel": "tool_call", "delta": "E1"},
        )
        # Different step -> hard barrier.
        s7 = await _emit(bus, payload={"step": 2, "delta": "F1"})
        s8 = await _emit(bus, payload={"step": 2, "delta": "F2"})
        # Non-delta events are hard barriers and never dropped.
        s9 = await _emit(
            bus,
            kind="step",
            payload={"step": 3, "state": "running", "tool": "bash"},
        )
        s10 = await _emit(bus, payload={"step": 3, "delta": "G1"})
        s11 = await _emit(bus, kind="final", payload={"text": "A1A2F1F2G1"})
        s12 = await _emit(bus, kind="state_sync", payload={"state": "settled"})

        chunks, cursor, scanned = await _replay_since(
            bus, "web:coal", after_seq=0, remaining=0
        )
        frames = _decode_frames(chunks)
        assert cursor == s12
        assert scanned == 12
        assert [f[0] for f in frames] == [
            s2,
            s3,
            s4,
            s5,
            s6,
            s8,
            s9,
            s10,
            s11,
            s12,
        ]
        deltas = [
            f[1]["payload"]["delta"]
            for f in frames
            if f[1]["kind"] == "text_delta"
        ]
        assert deltas == ["A1A2", "B1", "C1", "D1", "E1", "F1F2", "G1"]
        assert [f[1]["kind"] for f in frames[-3:]] == [
            "step",
            "text_delta",
            "final",
            "state_sync",
        ][-3:]
        assert s1 < s2 < s3 < s7 < s10
    finally:
        await ledger.close()


async def test_replay_limit_counts_source_events_and_resumes_cleanly(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "limit.db")
    bus = OutputEventBus(ledger)
    try:
        for i in range(150):
            await _emit(bus, payload={"step": 1, "delta": f"{i},"})
        await _emit(bus, kind="step", payload={"step": 2, "state": "running"})
        for i in range(100):
            await _emit(bus, payload={"step": 2, "delta": f"x{i},"})

        chunks_a, cursor_a, scanned_a = await _replay_since(
            bus, "web:coal", after_seq=0, remaining=205
        )
        frames_a = _decode_frames(chunks_a)
        assert scanned_a == 205
        assert cursor_a == 205
        # 64 + 64 + 22 deltas + 1 step + 54 deltas = 5 frames for 205 events.
        assert len(frames_a) == 5
        assert frames_a[-1][1]["payload"]["delta"].endswith("x53,")

        chunks_b, cursor_b, scanned_b = await _replay_since(
            bus, "web:coal", after_seq=cursor_a, remaining=0
        )
        frames_b = _decode_frames(chunks_b)
        assert scanned_b == 46
        assert cursor_b == 251
        assert len(frames_b) == 1
        assert frames_b[0][1]["payload"]["delta"] == "".join(
            f"x{i}," for i in range(54, 100)
        )
        combined = "".join(
            f[1]["payload"]["delta"]
            for f in [*frames_a, *frames_b]
            if f[1]["kind"] == "text_delta"
        )
        assert combined == "".join(
            [*(f"{i}," for i in range(150)), *(f"x{i}," for i in range(100))]
        )
    finally:
        await ledger.close()


async def test_replay_byte_cap_counts_utf8_bytes(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "bytes.db")
    bus = OutputEventBus(ledger)
    try:
        # 4-byte emoji * 8192 = 32768 bytes; 3 chunks exceed 32 KiB.
        piece = "😀" * 4096  # 16 KiB per delta
        for _ in range(3):
            await _emit(bus, payload={"step": 1, "delta": piece})
        chunks, _, scanned = await _replay_since(
            bus, "web:coal", after_seq=0, remaining=0
        )
        frames = _decode_frames(chunks)
        assert scanned == 3
        assert len(frames) == 2
        assert len(frames[0][1]["payload"]["delta"].encode("utf-8")) == (
            _DELTA_COALESCE_MAX_BYTES
        )
        assert "".join(f[1]["payload"]["delta"] for f in frames) == piece * 3
    finally:
        await ledger.close()


async def test_overflow_replay_coalesces_burst_and_preserves_live_tail(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "overflow.db")
    bus = OutputEventBus(ledger)
    try:
        async with bus.subscribe("web:coal"):
            for i in range(400):
                await _emit(
                    bus,
                    payload={
                        "step": 1,
                        "delta": f"seg{i}|",
                        **({"ttft_ms": 42} if i == 0 else {}),
                    },
                )
                if i == 199:
                    await _emit(
                        bus, task_id="d2", payload={"step": 1, "delta": "peer"}
                    )
                    await _emit(
                        bus,
                        kind="step",
                        payload={"step": 2, "state": "running"},
                    )
            await _emit(bus, kind="final", payload={"text": "done"})
            chunks = [
                c
                async for c in _sse_event_stream(
                    bus,
                    _fake_request(),
                    "web:coal",
                    after_seq=0,
                    max_events=403,
                )
            ]
            frames = _decode_frames(chunks)
            assert len(frames) <= 40
            t1_deltas = [
                f[1]["payload"]["delta"]
                for f in frames
                if f[1]["kind"] == "text_delta" and f[1]["task_id"] == "t1"
            ]
            assert "".join(t1_deltas) == "".join(f"seg{i}|" for i in range(400))
            assert t1_deltas[0].startswith("seg0|")
            first_t1 = next(
                f[1]
                for f in frames
                if f[1]["kind"] == "text_delta" and f[1]["task_id"] == "t1"
            )
            assert first_t1["payload"]["ttft_ms"] == 42
            peer = [
                f[1]["payload"]["delta"]
                for f in frames
                if f[1]["task_id"] == "d2"
            ]
            assert peer == ["peer"]
            kinds = [f[1]["kind"] for f in frames]
            assert kinds[-2:] == ["text_delta", "final"]
            assert "step" in kinds
            # Resuming from the last seq yields no duplicate events.
            replay_after = await _replay_since(
                bus,
                "web:coal",
                after_seq=frames[-1][0],
                remaining=0,
            )
            assert _decode_frames(replay_after[0]) == []
            assert replay_after[2] == 0
    finally:
        await ledger.close()


async def test_live_micro_batch_coalesces_queued_deltas_without_loss(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "live.db")
    bus = OutputEventBus(ledger)
    try:
        from nika.web.http_sse import _live_sse_event_stream

        async with bus.subscribe("web:coal") as queue:
            for i in range(40):
                await _emit(bus, payload={"step": 1, "delta": str(i)})
            await _emit(
                bus, task_id="t2", payload={"step": 1, "delta": "other"}
            )
            await _emit(bus, kind="final", payload={"text": "ok"})

            chunks: list[bytes] = []
            async for chunk in _live_sse_event_stream(
                bus,
                "web:coal",
                _fake_request(),
                queue,
                last_seq=0,
                max_events=42,
            ):
                chunks.append(chunk)
            frames = _decode_frames(chunks)
            # 32 + 8 deltas coalesced + peer delta + final = 4 frames.
            assert len(frames) == 4
            assert frames[0][1]["payload"]["delta"] == "".join(
                str(i) for i in range(32)
            )
            assert frames[1][1]["payload"]["delta"] == "".join(
                str(i) for i in range(32, 40)
            )
            assert frames[2][1]["payload"]["delta"] == "other"
            assert frames[3][1]["kind"] == "final"
    finally:
        await ledger.close()


async def test_live_micro_batch_stops_on_overflow_and_drains_exactly_once(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "mid-overflow.db")
    bus = OutputEventBus(ledger)
    try:
        async with bus.subscribe("web:coal") as queue:
            # One consumed first, then >256 queued to trigger overflow while
            # the micro-batch loop is draining get_nowait().
            for i in range(300):
                await _emit(bus, payload={"step": 1, "delta": f"{i}#"})
            first = await asyncio.wait_for(queue.get(), timeout=1)
            # Queue holds the newest 256 after dropping 1..44.
            assert first.seq == 45
            # Drain one batch from the already-overflowed queue: must replay
            # from seq=1 rather than skip the dropped gap.
            from nika.web.http_sse import _live_sse_event_stream

            chunks: list[bytes] = []
            async for chunk in _live_sse_event_stream(
                bus,
                "web:coal",
                _fake_request(),
                queue,
                last_seq=0,
                max_events=300,
            ):
                chunks.append(chunk)
            frames = _decode_frames(chunks)
            assert "".join(f[1]["payload"]["delta"] for f in frames) == (
                "".join(f"{i}#" for i in range(300))
            )
            assert frames[-1][0] == 300
    finally:
        await ledger.close()


async def test_http_events_limit_and_last_event_id_roundtrip(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "http.db")
    bus = OutputEventBus(ledger)
    auth = SingleUserAuth.from_plaintext("pw")
    try:
        await ledger.accept_ingress(
            IngressEnvelope(
                "ev1",
                "web",
                "web:coal",
                "hi",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await _emit(bus, payload={"step": 1, "delta": "h"})
        await _emit(bus, payload={"step": 1, "delta": "i"})
        s3 = await _emit(bus, kind="final", payload={"text": "hi"})
        await _emit(bus, kind="state_sync", payload={"state": "settled"})
        await _emit(bus, task_id="t2", payload={"step": 1, "delta": "next"})

        app = create_http_app(
            HttpDaemonDeps(
                feishu_adapter=FeishuAdapter(
                    scheduler=cast(Any, SimpleNamespace()),
                    allowlist=frozenset({"ou_owner"}),
                ),
                auth=auth,
                ledger=ledger,
                event_bus=bus,
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            r2 = await client.get("/api/threads/web:coal/events?limit=2")
            assert r2.status_code == 200
            frames2 = _decode_frames([r2.content])
            assert len(frames2) == 1
            assert frames2[0][0] == 2
            assert frames2[0][1]["payload"]["delta"] == "hi"

            r3 = await client.get("/api/threads/web:coal/events?limit=3")
            frames3 = _decode_frames([r3.content])
            assert len(frames3) == 2
            assert frames3[1][0] == s3

            r4 = await client.get(
                "/api/threads/web:coal/events?limit=3",
                headers={"Last-Event-ID": "2"},
            )
            frames4 = _decode_frames([r4.content])
            assert [f[0] for f in frames4] == [s3, s3 + 1, s3 + 2]
    finally:
        await ledger.close()


async def test_bfs_stream_permutations_preserve_exact_wire_order(
    tmp_path: Path,
) -> None:
    import itertools

    ops = [
        ("t1", "main", "s1", "text_delta", {"step": 1, "delta": "a"}),
        ("t1", "main", "s1", "text_delta", {"step": 1, "delta": "b"}),
        ("t1", "main", "s1", "step", {"step": 1, "state": "running"}),
        ("t2", "coder", "s2", "text_delta", {"step": 1, "delta": "x"}),
        ("t1", "main", "s1", "text_delta", {"step": 2, "delta": "c"}),
        ("t1", "main", "s1", "final", {"text": "abc"}),
    ]
    ledger = NikaLedger(tmp_path / "bfs.db")
    bus = OutputEventBus(ledger)
    try:
        for idx, perm in enumerate(itertools.permutations(range(len(ops)))):
            tk = f"web:bfs{idx}"
            expected: list[tuple[str, str, str, str, dict[str, Any]]] = []
            for pos in perm:
                tid, spec, sid, kind, payload = ops[pos]
                seq = await bus.emit(
                    thread_key=tk,
                    task_id=tid,
                    session_id=sid,
                    specialist=spec,
                    kind=kind,  # type: ignore[arg-type]
                    payload=payload,  # type: ignore[arg-type]
                )
                expected.append(
                    (str(seq), tid, spec, sid, kind, payload)  # type: ignore[arg-type]
                )
            chunks, _, scanned = await _replay_since(
                bus, tk, after_seq=0, remaining=0
            )
            frames = _decode_frames(chunks)
            assert scanned == len(ops)
            rebuilt: list[tuple[str, str, str, str, dict[str, Any]]] = []
            for _seq, wire in frames:
                rebuilt.append(
                    (
                        wire["task_id"],
                        wire["specialist"],
                        wire["session_id"],
                        wire["kind"],
                        wire["payload"],
                    )
                )
            # Expand each coalesced delta back into per-source-char pieces
            # only when the run had single-char deltas in this permutation.
            flat: list[tuple[str, str, str, str, Any]] = []
            for _seq, wire in frames:
                p = wire["payload"]
                if wire["kind"] == "text_delta":
                    for ch in p["delta"]:
                        flat.append(
                            (
                                wire["task_id"],
                                wire["specialist"],
                                wire["session_id"],
                                wire["kind"],
                                {
                                    **{
                                        k: v
                                        for k, v in p.items()
                                        if k != "first_seq"
                                    },
                                    "delta": ch,
                                },
                            )
                        )
                else:
                    flat.append(
                        (
                            wire["task_id"],
                            wire["specialist"],
                            wire["session_id"],
                            wire["kind"],
                            p,
                        )
                    )
            want = [row[1:] for row in expected]
            assert flat == want  # type: ignore[comparison-overlap]
    finally:
        await ledger.close()


async def test_replay_does_not_coalesce_deltas_across_retry_attempts(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "attempts.db")
    bus = OutputEventBus(ledger)
    try:
        for seq_delta in (("Hello", 1), ("Hello", 2), (" world!", 2)):
            text, att = seq_delta
            await bus.emit(
                thread_key="web:att",
                task_id="t1",
                session_id="s1",
                specialist="main",
                kind="text_delta",
                payload={"step": 1, "attempt": att, "delta": text},
            )
        chunks, _, _ = await _replay_since(
            bus, "web:att", after_seq=0, remaining=0
        )
        frames = _decode_frames(chunks)
        deltas = [w["payload"] for _s, w in frames if w["kind"] == "text_delta"]
        assert [d["delta"] for d in deltas] == ["Hello", "Hello world!"], deltas
        assert deltas[1]["first_seq"] == 2
    finally:
        await ledger.close()
