"""Stop per-token tool-arg fragments from filling `output_events`.

One streamed 8.7KB tool call used to persist ~400 `kind='step'` rows with
`payload.channel == 'tool_call'` (97% of the whole table). The write path now
keeps only the frame that introduces each streamed tool call, so the live
step label still clears its waiting timer while replay/fork output is
unchanged. `NIKA_PERSIST_TOOL_DELTAS=1` restores the old behaviour.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from nextloop import (
    ModelResponse,
    PreviewEvent,
    PreviewKind,
    ToolCall,
)
from starlette.requests import Request

from nika.contracts import (
    IngressEnvelope,
    OutputEvent,
    ReplyKind,
    ReplyTarget,
)
from nika.core.event_wire import _event_wire_dict
from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge
from nika.runtime.history_view import (
    TaskReplayCompactor,
    compact_history_events,
)
from nika.storage.ledger_records import _row_to_output
from nika.web.http_sse import (
    _iter_replay_since,
    _live_sse_event_stream,
    _ReplayState,
)
from nika.workspace.workspace_browser import _tool_hint_from_step
from tests.support import build_ledger_store

_PERSIST_ENV = "NIKA_PERSIST_TOOL_DELTAS"
_BIG_ARGS = json.dumps({"path": "src/big.py", "content": "A" * 8600})
_FRAGMENTS = 414


def _tool_fragments() -> list[str]:
    step = max(1, len(_BIG_ARGS) // _FRAGMENTS)
    return [
        _BIG_ARGS[i : i + step] for i in range(0, len(_BIG_ARGS), step)
    ]


async def _seed_bridge(
    tmp_path: Path,
    db_name: str = "tool_delta.db",
    *,
    card_bridge: Any = None,
) -> tuple[Any, Any, OutputEventBus, UnifiedPreviewBridge]:
    storage = build_ledger_store(tmp_path / db_name)
    dec = await storage.ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"ev_{db_name}",
            source="web",
            thread_key=f"web:{db_name}",
            prompt="hello",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    task = dec.task
    bus = OutputEventBus(storage.ledger)
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key=task.thread_key,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist="main",
        card_bridge=card_bridge,
    )
    return storage, task, bus, bridge


def _preview(
    task: Any,
    kind: PreviewKind,
    *,
    seq: int,
    step: int = 1,
    attempt: int = 1,
    delta: dict[str, Any] | None = None,
    snapshot: Any = None,
) -> PreviewEvent:
    return PreviewEvent(
        stream_id=f"stream_{task.task_id}",
        seq=seq,
        session_id=task.session_id,
        turn=1,
        step=step,
        attempt=attempt,
        kind=kind,
        delta=delta or {},
        snapshot=snapshot,
    )


def _publish_tool_stream(
    bridge: UnifiedPreviewBridge, task: Any, *, step: int = 1
) -> None:
    """Publish the token stream a provider emits for one 8.7KB tool call."""
    fragments = _tool_fragments()
    bridge.publish(
        _preview(task, PreviewKind.ATTEMPT_STARTED, seq=1, step=step)
    )
    for i, chunk in enumerate(fragments):
        bridge.publish(
            _preview(
                task,
                PreviewKind.DELTA,
                seq=2 + i,
                step=step,
                delta={
                    "channel": "tool_call",
                    "index": 0,
                    "call_id": "c0",
                    "name_delta": "write" if i == 0 else "",
                    "arguments_delta": chunk,
                },
            )
        )
    bridge.publish(
        _preview(
            task,
            PreviewKind.ATTEMPT_ENDED,
            seq=2 + len(fragments),
            step=step,
            snapshot=ModelResponse(
                tool_calls=(ToolCall("c0", "write", _BIG_ARGS),)
            ),
        )
    )
    bridge.publish(
        _preview(
            task,
            PreviewKind.DELTA,
            seq=3 + len(fragments),
            step=step,
            delta={"channel": "content", "delta": "done"},
        )
    )


def _task_rows(db_path: Path, task_id: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return list(
            conn.execute(
                "SELECT * FROM output_events "
                "WHERE task_id = ? ORDER BY seq ASC",
                (task_id,),
            )
        )
    finally:
        conn.close()


def _tool_call_frames(rows: Sequence[sqlite3.Row]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        if payload.get("channel") == "tool_call":
            out.append(payload)
    return out


async def test_streamed_tool_args_persist_one_frame(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv(_PERSIST_ENV, raising=False)
    storage, task, _bus, bridge = await _seed_bridge(tmp_path)
    _publish_tool_stream(bridge, task)
    await bridge.flush()

    rows = _task_rows(tmp_path / "tool_delta.db", task.task_id)
    frames = _tool_call_frames(rows)
    assert len(frames) == 1, f"{len(frames)} tool fragments persisted"
    assert frames[0]["step"] == 1
    assert frames[0]["index"] == 0
    assert frames[0]["name"] == "write"
    assert len(rows) <= 6, [str(r["kind"]) for r in rows]
    snapshots = [
        json.loads(str(r["payload_json"]))
        for r in rows
        if json.loads(str(r["payload_json"])).get("tools")
    ]
    assert snapshots, "step-final tools snapshot must still be written"
    assert snapshots[-1]["tools"][0]["name"] == "write"
    # Workspace/scratch path hints survive on the step-final snapshot.
    assert _tool_hint_from_step(
        "write", snapshots[-1]["tools"][0]
    ) == {"op": "write", "path": "src/big.py"}


class _RecordingCardBridge:
    """In-memory stand-in for the IM progress card bridge."""

    def __init__(self) -> None:
        self.events: list[PreviewEvent] = []
        self.flushed = 0

    def publish(self, event: PreviewEvent) -> None:
        self.events.append(event)

    async def flush(self) -> None:
        self.flushed += 1


async def test_progress_card_still_sees_every_tool_fragment(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Dropping DB rows must not thin out the in-memory progress stream."""
    monkeypatch.delenv(_PERSIST_ENV, raising=False)
    card = _RecordingCardBridge()
    storage, task, _bus, bridge = await _seed_bridge(
        tmp_path, "progress_card.db", card_bridge=card
    )
    _publish_tool_stream(bridge, task)
    await bridge.flush()

    arg_events = [
        ev
        for ev in card.events
        if ev.kind == PreviewKind.DELTA
        and ev.delta.get("channel") == "tool_call"
    ]
    assert len(arg_events) == len(_tool_fragments())
    assert "".join(
        str(ev.delta.get("arguments_delta")) for ev in arg_events
    ) == _BIG_ARGS
    rows = _task_rows(tmp_path / "progress_card.db", task.task_id)
    assert len(_tool_call_frames(rows)) == 1


async def test_rollback_switch_restores_per_token_rows(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv(_PERSIST_ENV, "1")
    storage, task, _bus, bridge = await _seed_bridge(
        tmp_path, "tool_delta_legacy.db"
    )
    _publish_tool_stream(bridge, task)
    await bridge.flush()

    rows = _task_rows(tmp_path / "tool_delta_legacy.db", task.task_id)
    frames = _tool_call_frames(rows)
    assert len(frames) == len(_tool_fragments())
    assert "".join(str(f["args_delta"]) for f in frames) == _BIG_ARGS


async def _collect_task_events(
    tmp_path: Path, monkeypatch: Any, *, env_value: str, db_name: str
) -> list[OutputEvent]:
    if env_value:
        monkeypatch.setenv(_PERSIST_ENV, env_value)
    else:
        monkeypatch.delenv(_PERSIST_ENV, raising=False)
    storage, task, _bus, bridge = await _seed_bridge(tmp_path, db_name)
    _publish_tool_stream(bridge, task)
    bridge.publish(
        _preview(
            task,
            PreviewKind.ATTEMPT_STARTED,
            seq=500,
            step=2,
        )
    )
    bridge.publish(
        _preview(
            task,
            PreviewKind.DELTA,
            seq=501,
            step=2,
            delta={"channel": "content", "delta": "next"},
        )
    )
    await bridge.flush()
    rows = _task_rows(tmp_path / db_name, task.task_id)
    return [_row_to_output(r) for r in rows]


_IDENTITY_KEYS = ("seq", "thread_key", "task_id", "session_id", "created_at")


def _wire(events: Sequence[OutputEvent]) -> str:
    """Wire bytes minus per-DB identity/clock fields (two DBs compared)."""
    out: list[dict[str, Any]] = []
    for ev in events:
        wire = _event_wire_dict(ev)
        for key in _IDENTITY_KEYS:
            wire.pop(key, None)
        payload = dict(wire.get("payload") or {})
        payload.pop("context", None)
        # `first_seq` is a per-DB event position (like `seq`), not render text:
        # merged deltas carry it so the client can trim straddling replay frames.
        payload.pop("first_seq", None)
        wire["payload"] = payload
        out.append(wire)
    return json.dumps(out, ensure_ascii=False)


async def test_terminal_replay_identical_with_and_without_tool_deltas(
    tmp_path: Path, monkeypatch: Any
) -> None:
    legacy = await _collect_task_events(
        tmp_path, monkeypatch, env_value="1", db_name="replay_legacy.db"
    )
    current = await _collect_task_events(
        tmp_path, monkeypatch, env_value="", db_name="replay_current.db"
    )
    assert len(legacy) > len(current)

    legacy_kept = frozenset({legacy[0].task_id})
    current_kept = frozenset({current[0].task_id})
    assert _wire(
        compact_history_events(legacy, kept_task_ids=legacy_kept)
    ) == _wire(compact_history_events(current, kept_task_ids=current_kept))

    def _fork_events(events: Sequence[OutputEvent]) -> list[OutputEvent]:
        compactor = TaskReplayCompactor()
        for ev in events:
            compactor.add(ev)
        return compactor.finish()

    assert _wire(_fork_events(legacy)) == _wire(_fork_events(current))


async def test_cut_off_stream_still_replays_one_tool_frame(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A task interrupted mid-args keeps exactly one tool-call replay frame."""

    async def _collect(env_value: str, db_name: str) -> list[OutputEvent]:
        if env_value:
            monkeypatch.setenv(_PERSIST_ENV, env_value)
        else:
            monkeypatch.delenv(_PERSIST_ENV, raising=False)
        storage, task, _bus, bridge = await _seed_bridge(tmp_path, db_name)
        fragments = _tool_fragments()
        bridge.publish(
            _preview(task, PreviewKind.ATTEMPT_STARTED, seq=1, step=1)
        )
        for i, chunk in enumerate(fragments):
            bridge.publish(
                _preview(
                    task,
                    PreviewKind.DELTA,
                    seq=2 + i,
                    step=1,
                    delta={
                        "channel": "tool_call",
                        "index": 0,
                        "call_id": "c0",
                        "name_delta": "write" if i == 0 else "",
                        "arguments_delta": chunk,
                    },
                )
            )
        await bridge.flush()
        return [
            _row_to_output(r)
            for r in _task_rows(tmp_path / db_name, task.task_id)
        ]

    legacy = await _collect("1", "cut_legacy.db")
    current = await _collect("", "cut_current.db")
    legacy_replay = compact_history_events(
        legacy, kept_task_ids=frozenset({legacy[0].task_id})
    )
    current_replay = compact_history_events(
        current, kept_task_ids=frozenset({current[0].task_id})
    )
    legacy_frames = [
        e for e in legacy_replay if e.payload.get("channel") == "tool_call"
    ]
    current_frames = [
        e for e in current_replay if e.payload.get("channel") == "tool_call"
    ]
    assert len(legacy_frames) == len(current_frames) == 1
    assert current_frames[0].payload["name"] == "write"
    assert len(legacy_replay) == len(current_replay)


def _sse_request() -> Request:
    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/threads/web:sse/events",
            "headers": [],
            "query_string": b"",
        },
        receive=_receive,
    )


def _frame_payloads(
    frames: Sequence[bytes],
) -> list[tuple[int, dict[str, Any]]]:
    out: list[tuple[int, dict[str, Any]]] = []
    for raw in frames:
        seq = 0
        data: dict[str, Any] = {}
        for line in raw.decode("utf-8").splitlines():
            if line.startswith("id: "):
                seq = int(line[4:])
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        out.append((seq, data))
    return out


async def _collect_live_frames(
    bus: OutputEventBus,
    thread_key: str,
    queue: asyncio.Queue[Any],
    expect: int,
) -> list[bytes]:
    frames: list[bytes] = []
    stream = _live_sse_event_stream(
        bus,
        thread_key,
        _sse_request(),
        queue,
        last_seq=0,
        max_events=expect,
    )

    async def _consume() -> None:
        async for frame in stream:
            frames.append(frame)

    await asyncio.wait_for(_consume(), timeout=10.0)
    return frames


async def test_live_and_replay_sse_keep_monotonic_cursor(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv(_PERSIST_ENV, raising=False)
    storage, task, bus, bridge = await _seed_bridge(tmp_path, "sse.db")
    async with bus.subscribe(task.thread_key) as queue:
        _publish_tool_stream(bridge, task)
        await bridge.flush()
        expected = len(_task_rows(tmp_path / "sse.db", task.task_id))
        assert expected <= 6, expected
        live_frames = await _collect_live_frames(
            bus, task.thread_key, queue, expected
        )
    live = _frame_payloads(live_frames)
    assert len(live) == expected
    seqs = [seq for seq, _ in live]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)
    tool_frames = [
        data
        for _seq, data in live
        if data["payload"].get("channel") == "tool_call"
    ]
    assert len(tool_frames) == 1
    assert tool_frames[0]["payload"]["name"] == "write"
    assert any(
        data["payload"].get("tools") for _seq, data in live
    ), "step-final tools snapshot must reach live SSE"

    state = _ReplayState(cursor=0)
    replay = _frame_payloads(
        [
            frame
            async for frame in _iter_replay_since(
                bus, task.thread_key, state=state, remaining=0
            )
        ]
    )
    replay_seqs = [seq for seq, _ in replay]
    assert replay_seqs == sorted(replay_seqs)
    assert state.cursor == max(replay_seqs)
    assert any(
        data["payload"].get("channel") == "tool_call"
        for _seq, data in replay
    )
