"""FTS5 trace search tool and two-stage safe physical purge.

Spec / Ownership:
- Exposes 'search_trace' querying Nika's independent trace_search_fts table.
- Implements Contract 3.3 Stage-2 physical purge: ONLY purges threads where
  archived_at AND dreamed_at are set AND (exported_at IS NOT NULL OR past
  retention_days), calling nextloop's official `store.delete_session(sid)`
  before clearing Nika-owned FTS5 rows, output_events, and attachments.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

from nextloop import (
    Completed,
    EventStore,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .attachments import AttachmentStore
from .config import DEFAULT_ARCHIVE_PURGE_RETENTION_DAYS
from .db import NikaLedger
from .tools import NikaToolRuntime

SEARCH_TRACE_SPEC = ToolSpec(
    name="search_trace",
    description=(
        "Full-text search past conversation traces across Feishu, Web, "
        "Cron, and Pocket sessions (powered by Nika's independent FTS5)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1},
            "source": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 30},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)


def register_trace_tools(
    runtime: NikaToolRuntime, ledger: NikaLedger
) -> None:
    """Register 'search_trace' onto runtime."""

    async def _handle(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        query = str(args["query"]).strip()
        raw_src = str(args.get("source", "")).strip() or None
        limit = int(args.get("limit", 10))
        hits = await ledger.search_trace_fts(query, source=raw_src, limit=limit)
        if not hits:
            return Completed(f"No trace matches for: {query}")
        lines = [
            f"- [{h.source}:{h.specialist}] thread={h.thread_key} "
            f"session={h.session_id} @ {h.occurred_at}\n  {h.snippet}"
            for h in hits
        ]
        return Completed("\n".join(lines))

    runtime.register(SEARCH_TRACE_SPEC, _handle)


async def _purge_attachment_dirs(
    ledger: NikaLedger,
    attachments: AttachmentStore,
    thread_key: str,
    session_ids: Sequence[str],
) -> None:
    for sid in session_ids:
        await asyncio.to_thread(attachments.delete_session_dir, sid)
    await asyncio.to_thread(attachments.delete_session_dir, thread_key)
    ingress_keys = await ledger.list_ingress_attachment_keys(thread_key)
    extra_keys = (set(ingress_keys) - set(session_ids)) - {thread_key}
    for key in sorted(extra_keys):
        await asyncio.to_thread(attachments.delete_session_dir, key)


async def purge_eligible_threads(
    ledger: NikaLedger,
    store: EventStore,
    attachments: AttachmentStore | None = None,
    *,
    retention_days: int = DEFAULT_ARCHIVE_PURGE_RETENTION_DAYS,
) -> list[str]:
    """Execute Contract 3.3 Stage-2 safe physical purge via store.delete_session."""
    eligible = await ledger.list_purgeable_threads(
        retention_days=retention_days
    )
    purged: list[str] = []
    for thread in eligible:
        tasks = await ledger.list_tasks_for_thread(thread.thread_key)
        sids = list({t.session_id for t in tasks if t.session_id})
        if thread.last_session_id and thread.last_session_id not in sids:
            sids.append(thread.last_session_id)
        for sid in sids:
            await store.delete_session(sid)
        if attachments is not None:
            await _purge_attachment_dirs(
                ledger, attachments, thread.thread_key, sids
            )
        await ledger.delete_thread_search_and_events(thread.thread_key, sids)
        await ledger.mark_thread_purged(thread.thread_key)
        purged.append(thread.thread_key)
    return purged
