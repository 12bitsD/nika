"""Secret-redacted trajectory export grouped into specialist JSONL files."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from nextloop import SQLiteEventStore

from nika.config import _resolve_db_path
from nika.core.file_snapshot import _atomic_output
from nika.error_view import redact_secrets
from nika.runtime.sessions import iter_surface_messages
from nika.storage.db import NikaLedger, TaskRecord

_redact_secrets = redact_secrets


async def _export_task_row(
    store: SQLiteEventStore, task: TaskRecord
) -> dict[str, Any]:
    events = await store.load_surface(task.session_id)
    msgs = [
        {"role": role, "content": _redact_secrets(content)}
        for _, _, role, content in iter_surface_messages(
            events, exclude_working_context=False
        )
    ]
    return {
        "task_id": task.task_id,
        "session_id": task.session_id,
        "specialist": str(task.specialist),
        "status": task.status.value,
        "report_status": task.report_status.value if task.report_status else "",
        "messages": msgs,
    }


_SPECIALIST_EXPORT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _write_grouped_jsonl(
    out_dir: Path, rows: Sequence[dict[str, Any]]
) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    grouped: dict[str, list[str]] = {}
    for row in rows:
        specialist = str(row["specialist"])
        if not _SPECIALIST_EXPORT_NAME_RE.fullmatch(specialist):
            raise ValueError(
                f"Unsafe specialist name for export: {specialist!r}"
            )
        grouped.setdefault(specialist, []).append(
            json.dumps(row, ensure_ascii=False)
        )
    counts: dict[str, int] = {}
    for spec, lines in grouped.items():
        with _atomic_output(out_dir / f"{spec}.jsonl", f".{spec}-") as tmp_path:
            tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        counts[spec] = len(lines)
    return counts


async def _export_async(db_path: Path, out_dir: Path) -> dict[str, int]:
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        tasks = await ledger.list_settled_tasks()
        by_session: dict[str, TaskRecord] = {}
        for t in tasks:
            by_session[t.session_id] = t
        rows = [await _export_task_row(store, t) for t in by_session.values()]
        written = await asyncio.to_thread(_write_grouped_jsonl, out_dir, rows)
        for thread_key in {t.thread_key for t in tasks}:
            await ledger.mark_thread_exported(thread_key)
        return written
    finally:
        store.close()
        await ledger.close()


def _cmd_export(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Export secret-redacted settled trajectories grouped by specialist."""
    del env
    db_path = _resolve_db_path(ns.db, Path(ns.home).expanduser())
    counts = asyncio.run(_export_async(db_path, Path(ns.out)))
    print(json.dumps({"status": "ok", "exported": counts}))
    return 0
