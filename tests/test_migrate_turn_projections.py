"""End-to-end tests for scripts/migrate_turn_projections.py."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from nika.contracts import (
    IngressEnvelope,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
)
from nika.storage.db import NikaLedger

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "migrate_turn_projections.py"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


async def _seed_v19_like_db(db_path: Path) -> list[str]:
    ledger = NikaLedger(db_path)
    tids: list[str] = []
    try:
        for tk in ("web:mig_a", "web:mig_b"):
            for i in range(4):
                dec = await ledger.accept_ingress(
                    IngressEnvelope(
                        event_id=f"{tk}:ev{i}",
                        source="web",
                        thread_key=tk,
                        prompt=f"prompt {tk} {i}",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                assert dec.task is not None
                tid = dec.task.task_id
                tids.append(tid)
                await ledger.mark_task_running(tid)
                items: list[tuple[OutputEventKind, dict[str, Any]]] = [
                    ("task_started", {"kind": "ingress", "prompt": "p"})
                ]
                for step in range(1, 4):
                    items.append(("step", {"step": step, "status": "running"}))
                    for _ in range(15):
                        items.append(("text_delta", {"step": step, "delta": f"s{step} "}))
                if i < 3:
                    items.append(("final", {"text": "final body"}))
                await ledger.append_output_events_batch(
                    thread_key=tk,
                    task_id=tid,
                    session_id=dec.task.session_id,
                    specialist="main",
                    items=items,
                )
                if i == 1:
                    # Leave an active (queued/running) turn interleaved between
                    # terminal turns so ordinal ranks include non-terminal rows.
                    continue
                if i < 3:
                    await ledger.settle_delivered(tid, f"m_{i}", "summary")
    finally:
        await ledger.close()
    return tids


async def test_cli_backup_backfill_resume_verify_and_restore(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "mig.db"
    tids = await _seed_v19_like_db(db_path)

    # Simulate an un-backfilled database with an active dispatch interleaved
    # between terminal turns (ordinal must count all visible tasks).
    raw = sqlite3.connect(db_path)
    raw.execute("DELETE FROM turn_projections")
    raw.execute(
        "UPDATE tasks SET status = 'need_decision' WHERE task_id = ?", (tids[1],)
    )
    raw.commit()
    raw.close()

    backup_dir = tmp_path / "backups"
    res = _run_cli("--db", str(db_path), "--backup-dir", str(backup_dir), "--batch-size", "2")
    assert res.returncode == 0, res.stderr + res.stdout
    backups = list(backup_dir.glob("mig-*.db"))
    manifests = list(backup_dir.glob("mig-*.manifest.json"))
    assert len(backups) == 1 and len(manifests) == 1
    manifest = json.loads(manifests[0].read_text())
    assert manifest["sha256"] == hashlib.sha256(backups[0].read_bytes()).hexdigest()

    # Byte-for-byte verification against raw replay.
    ver = _run_cli("--db", str(db_path), "--verify")
    assert ver.returncode == 0, ver.stdout
    vbody = json.loads(ver.stdout)
    assert vbody["ok"] is True and vbody["checked"] >= 3

    # Partial wipe -> re-run resumes and rebuilds only missing ones.
    raw = sqlite3.connect(db_path)
    raw.execute("DELETE FROM turn_projections WHERE thread_key = 'web:mig_a'")
    mig_a_terminal = raw.execute(
        "SELECT COUNT(*) FROM tasks WHERE thread_key = 'web:mig_a' "
        "AND status IN ('done', 'failed', 'interrupted', 'blocked')"
    ).fetchone()[0]
    raw.commit()
    raw.close()
    res2 = _run_cli("--db", str(db_path), "--no-backup")
    assert res2.returncode == 0, res2.stderr
    assert f'"materialized": {mig_a_terminal}' in res2.stdout
    assert _run_cli("--db", str(db_path), "--verify").returncode == 0

    # Corrupt one projection -> verify must fail with non-zero exit.
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE turn_projections SET events_json = '[]' WHERE thread_key = 'web:mig_b'"
    )
    raw.commit()
    raw.close()
    bad = _run_cli("--db", str(db_path), "--verify")
    assert bad.returncode == 1
    assert "byte mismatch" in bad.stdout

    # Restore refuses without --yes, succeeds with --yes, and clears derived cache.
    target = tmp_path / "restored.db"
    target.write_text("existing")
    refuse = _run_cli("--db", str(target), "--restore", str(backups[0]))
    assert refuse.returncode != 0
    ok = _run_cli("--db", str(target), "--restore", str(backups[0]), "--yes")
    assert ok.returncode == 0, ok.stderr + ok.stdout
    restored = sqlite3.connect(target)
    try:
        cnt = restored.execute("SELECT COUNT(*) FROM turn_projections").fetchone()[0]
        assert cnt == 0  # backup was taken before backfill
    finally:
        restored.close()
