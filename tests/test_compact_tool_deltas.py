"""`scripts/compact_tool_deltas.py` governance tool contracts."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from nextloop import ModelResponse, PreviewEvent, PreviewKind, ToolCall

from nika.contracts import (
    IngressEnvelope,
    OutputEvent,
    ReplyKind,
    ReplyTarget,
    TaskStatus,
)
from nika.core.event_wire import _event_wire_dict
from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge
from nika.runtime.history_view import compact_history_events
from nika.storage.ledger_records import _row_to_output
from tests.support import REPO_ROOT, build_ledger_store

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import compact_tool_deltas as ctool  # noqa: E402  # type: ignore

_ARGS = json.dumps({"path": "src/big.py", "content": "A" * 4000})
_FRAGMENTS = 60


def _wire(events: list[OutputEvent]) -> str:
    return json.dumps(
        [_event_wire_dict(e) for e in events], ensure_ascii=False
    )


def _events(db_path: Path, task_id: str) -> list[OutputEvent]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM output_events WHERE task_id = ? ORDER BY seq ASC",
            (task_id,),
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_output(r) for r in rows]


def _count(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return int(
            conn.execute("SELECT COUNT(*) FROM output_events").fetchone()[0]
        )
    finally:
        conn.close()


async def _seed_legacy_db(
    tmp_path: Path, *, terminal: bool
) -> tuple[Path, str]:
    db_path = tmp_path / "legacy.db"
    storage = build_ledger_store(db_path)
    ledger = storage.ledger
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"ev_{terminal}",
            source="web",
            thread_key=f"web:legacy:{terminal}",
            prompt="hello",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    task = dec.task
    bridge = UnifiedPreviewBridge(
        bus=OutputEventBus(ledger),
        thread_key=task.thread_key,
        task_id=task.task_id,
        session_id=task.session_id,
        specialist="main",
    )
    step = max(1, len(_ARGS) // _FRAGMENTS)
    deltas = [
        _ARGS[i : i + step] for i in range(0, len(_ARGS), step)
    ]
    bridge.publish(
        PreviewEvent(
            stream_id="st",
            seq=1,
            session_id=task.session_id,
            turn=1,
            step=1,
            attempt=1,
            kind=PreviewKind.ATTEMPT_STARTED,
            delta={},
        )
    )
    for i, chunk in enumerate(deltas):
        bridge.publish(
            PreviewEvent(
                stream_id="st",
                seq=2 + i,
                session_id=task.session_id,
                turn=1,
                step=1,
                attempt=1,
                kind=PreviewKind.DELTA,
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
        PreviewEvent(
            stream_id="st",
            seq=2 + len(deltas),
            session_id=task.session_id,
            turn=1,
            step=1,
            attempt=1,
            kind=PreviewKind.ATTEMPT_ENDED,
            delta={},
            snapshot=ModelResponse(
                tool_calls=(ToolCall("c0", "write", _ARGS),)
            ),
        )
    )
    await bridge.flush()
    if terminal:
        await ledger.set_task_status(task.task_id, TaskStatus.DONE)
    return db_path, task.task_id


async def test_dry_run_apply_and_verify(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    monkeypatch.setenv("NIKA_PERSIST_TOOL_DELTAS", "1")
    db_path, terminal_task = await _seed_legacy_db(tmp_path, terminal=True)
    _, open_task = await _seed_legacy_db(tmp_path, terminal=False)
    monkeypatch.delenv("NIKA_PERSIST_TOOL_DELTAS", raising=False)

    before_all = _count(db_path)
    before_terminal = _events(db_path, terminal_task)
    before_open = _events(db_path, open_task)
    replay_before = compact_history_events(
        before_terminal, kept_task_ids=frozenset({terminal_task})
    )
    assert len(before_terminal) > _FRAGMENTS
    assert len(before_open) > _FRAGMENTS

    rc = ctool.main(["--db", str(db_path), "--dry-run"])
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["rows_to_delete"] >= _FRAGMENTS
    assert dry["terminal_tasks"] == 1
    assert _count(db_path) == before_all

    backup_dir = tmp_path / "bk"
    rc = ctool.main(
        [
            "--db",
            str(db_path),
            "--apply",
            "--backup-dir",
            str(backup_dir),
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["verify_ok"] is True
    assert summary["compacted_tasks"] == 1
    assert summary["rows_deleted"] == dry["rows_to_delete"]
    backup = Path(summary["backup"]["backup_db"])
    assert await asyncio.to_thread(backup.is_file)
    manifest = backup.with_suffix(".manifest.json")
    assert await asyncio.to_thread(manifest.is_file)

    after_terminal = _events(db_path, terminal_task)
    after_open = _events(db_path, open_task)
    # One surviving fragment per (task, step, index), non-terminal untouched.
    fragments = [
        e for e in after_terminal
        if e.payload.get("channel") == "tool_call"
    ]
    assert len(fragments) == 1
    assert fragments[0].payload["args_delta"].endswith('"}')
    assert [e.payload for e in after_open] == [
        e.payload for e in before_open
    ]
    assert _count(db_path) == before_all - summary["rows_deleted"]
    assert _wire(
        compact_history_events(
            after_terminal, kept_task_ids=frozenset({terminal_task})
        )
    ) == _wire(replay_before)

    rc = ctool.main(
        ["--db", str(db_path), "--verify", "--reference", str(backup)]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["checked_tasks"] == 1

    # Idempotent: a second apply finds nothing left to compact.
    rc = ctool.main(["--db", str(db_path), "--apply", "--no-backup"])
    assert rc == 0
    second = json.loads(capsys.readouterr().out)
    assert second["rows_deleted"] == 0
    assert second["compacted_tasks"] == 0


async def test_verify_detects_replay_drift(tmp_path: Path) -> None:
    db_path, terminal_task = await _seed_legacy_db(tmp_path, terminal=True)
    reference = tmp_path / "reference.db"
    conn = sqlite3.connect(str(reference))
    src = sqlite3.connect(str(db_path))
    try:
        src.backup(conn)
    finally:
        conn.close()
        src.close()
    # Drop the step-final tools snapshot: replay must differ.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "DELETE FROM output_events WHERE task_id = ? AND kind = 'step' "
            "AND payload_json LIKE '%\"tools\": [%'",
            (terminal_task,),
        )
        conn.commit()
    finally:
        conn.close()
    rc = ctool.main(
        ["--db", str(db_path), "--verify", "--reference", str(reference)]
    )
    assert rc == 1


def test_cli_requires_single_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()
    assert ctool.main(["--db", str(db_path)]) == 2
    assert ctool.main(["--db", str(db_path), "--verify"]) == 2
    assert (
        ctool.main(["--db", str(tmp_path / "missing.db"), "--dry-run"]) == 2
    )
