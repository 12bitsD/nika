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

from .db import NikaLedger, TaskRecord
from .ops import _atomic_output, _resolve_db_path
from .sessions import iter_surface_messages

REDACT_TOKEN_RE = re.compile(
    r"(-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?"
    r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    r"|sk-[A-Za-z0-9_-]{12,}"
    r"|(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{30,})",
    re.IGNORECASE,
)

_SECRET_KEY_PATTERN = (
    r"(?:[A-Za-z_][A-Za-z0-9_]*"
    r"(?:_API_KEY|_ACCESS_KEY|_PRIVATE_KEY|_SECRET|_SECRET_KEY|_TOKEN"
    r"|_PASSWORD|_ENCRYPT_KEY)"
    r"|token|access_token|refresh_token|callback_token|verification_token"
    r"|encrypt_key|api_key|secret|app_secret|client_secret|password"
    r"|private_key|nika_session"
    r"|accessToken|refreshToken|callbackToken|verificationToken|encryptKey"
    r"|apiKey|appSecret|clientSecret)"
)

REDACT_KV_RE = re.compile(
    rf'("{_SECRET_KEY_PATTERN}"\s*:\s*")((?:\\.|[^"\\])*)(")',
    re.IGNORECASE,
)

REDACT_ENV_KV_RE = re.compile(
    rf"(?P<prefix>(?<![A-Za-z0-9_])(?:export\s+)?(?P<quote>[\"']?)"
    rf"{_SECRET_KEY_PATTERN}"
    r"(?P=quote))(?P<spacing>\s*(?:=|:)\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'"
    r"|[^\r\n,;\"'\]\}]+?(?=\s+#|\r?$|[\"'\]\},;]))",
    re.IGNORECASE | re.MULTILINE,
)


def _redact_secrets(text: str) -> str:
    """Scrub bearer tokens and JSON, shell, env, or YAML secret fields."""
    step1 = REDACT_TOKEN_RE.sub("[REDACTED]", text)
    step2 = REDACT_KV_RE.sub(r"\1[REDACTED]\3", step1)

    def _replace_env_secret(match: re.Match[str]) -> str:
        value = match.group("value")
        redacted = (
            f"{value[0]}[REDACTED]{value[0]}"
            if value[:1] in ('"', "'")
            else "[REDACTED]"
        )
        return f"{match.group('prefix')}{match.group('spacing')}{redacted}"

    return REDACT_ENV_KV_RE.sub(_replace_env_secret, step2)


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
