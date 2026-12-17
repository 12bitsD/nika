"""Daemon maintenance: retention, housekeeping, and dreaming orchestration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from nextloop import ModelProvider, SQLiteEventStore

from nika.config import NikaConfig
from nika.core.attachments import AttachmentStore
from nika.memory.wiki_registry import WikiRegistry
from nika.models.models import RoutingModelProvider, configured_model_alias
from nika.skills.trace_tools import purge_eligible_threads
from nika.storage.db import WAL_TRUNCATE_THRESHOLD_BYTES, NikaLedger

from .dreaming import (
    DreamingEngine,
    DreamingProposal,
    SessionDreamingEngine,
    make_model_analyzer,
    make_session_analyzer,
)


def _build_dreaming_engine(
    *,
    cfg: NikaConfig,
    ledger: NikaLedger,
    store: SQLiteEventStore,
    memory_dir: Path | None,
    wiki_registry: WikiRegistry | None,
    main_routing: RoutingModelProvider | None,
    fallback_provider: ModelProvider,
    engine_factory: Callable[..., DreamingEngine] | None = None,
    analyzer_factory: (
        Callable[
            [ModelProvider], Callable[[str], Awaitable[DreamingProposal]]
        ]
        | None
    ) = None,
) -> DreamingEngine | None:
    if memory_dir is None:
        return None
    def _resolve_provider() -> ModelProvider:
        if main_routing is None:
            return fallback_provider
        alias = (
            "dreaming"
            if "dreaming" in cfg.models
            and "dreaming" not in cfg.specialists
            else configured_model_alias(cfg, "dreaming")
        )
        candidate = main_routing.for_specialist("dreaming", alias)
        if candidate.has_usable_backend():
            return candidate
        return fallback_provider

    provider = _resolve_provider()
    use_session = bool(cfg.dreaming.session_pipeline)
    resolved_engine = engine_factory or (
        SessionDreamingEngine if use_session else DreamingEngine
    )
    resolved_analyzer = analyzer_factory or (
        make_session_analyzer if use_session else make_model_analyzer
    )
    kwargs: dict[str, Any] = {
        "ledger": ledger,
        "store": store,
        "memory_dir": memory_dir,
        "analyzer": resolved_analyzer(provider),
        "wiki_registry": wiki_registry,
    }
    if resolved_engine is DreamingEngine:
        kwargs["provider_factory"] = _resolve_provider
    return resolved_engine(**kwargs)


class _ServeMaintenance:
    def __init__(
        self,
        *,
        cfg: NikaConfig,
        ledger: NikaLedger,
        store: SQLiteEventStore,
        attachments: AttachmentStore,
        dreaming: DreamingEngine | None,
        purge_threads: Callable[..., Awaitable[list[str]]] = (
            purge_eligible_threads
        ),
    ) -> None:
        self._cfg = cfg
        self._ledger = ledger
        self._store = store
        self._attachments = attachments
        self._dreaming = dreaming
        self._run_lock = asyncio.Lock()
        self._purge_threads = purge_threads
        self._last_housekeeping_at: datetime | None = None
        self._last_poll_at: datetime | None = None
        self._last_nightly_day = ""

    def reconfigure(
        self, cfg: NikaConfig, dreaming: DreamingEngine | None
    ) -> None:
        self._cfg = cfg
        self._dreaming = dreaming

    async def poll(self, *, now: datetime | None = None) -> None:
        if self._run_lock.locked():
            return
        async with self._run_lock:
            current = now or datetime.now(UTC)
            cfg = self._cfg
            if self._housekeeping_due(current):
                await asyncio.to_thread(self._attachments.prune_expired)
                await self._purge_threads(
                    self._ledger,
                    self._store,
                    self._attachments,
                    retention_days=cfg.runtime.archive_purge_retention_days,
                )
                await self._ledger.cleanup_outbox_history()
                await self._ledger.prune_output_events(
                    retention_days=cfg.runtime.output_events_retention_days
                )
                await self._ledger.checkpoint_wal(mode="PASSIVE")
                if (
                    self._ledger.wal_size_bytes()
                    > WAL_TRUNCATE_THRESHOLD_BYTES
                ):
                    await self._ledger.checkpoint_wal(mode="TRUNCATE")
                self._last_housekeeping_at = current
            if self._dreaming is not None:
                await self._poll_dreaming(current)
            self._last_poll_at = current

    def _housekeeping_due(self, now: datetime) -> bool:
        return (
            self._last_housekeeping_at is None
            or now - self._last_housekeeping_at >= timedelta(hours=1)
        )

    async def _poll_dreaming(self, now: datetime) -> None:
        dreaming = self._dreaming
        if dreaming is None:
            return
        cfg = self._cfg
        catchup = await dreaming.run_if_catchup_due(
            now=now,
            max_age_hours=cfg.dreaming.catchup_max_age_hours,
        )
        if catchup is not None:
            return
        undreamed = await self._ledger.list_undreamed_threads(limit=None)
        if await self._run_nightly_if_due(now, len(undreamed)):
            return
        if not undreamed:
            return
        activities: list[datetime] = []
        for thread in undreamed:
            activity = datetime.fromisoformat(
                thread.updated_at.replace("Z", "+00:00")
            )
            if activity.tzinfo is None:
                activity = activity.replace(tzinfo=UTC)
            activities.append(activity)
        idle_for = now - max(activities)
        if idle_for >= timedelta(
            seconds=cfg.dreaming.idle_trigger_seconds
        ):
            await dreaming.run_once(now_iso=now.isoformat())

    async def _run_nightly_if_due(
        self, now: datetime, pending_threads: int
    ) -> bool:
        dreaming = self._dreaming
        if dreaming is None:
            return False
        day = now.date().isoformat()
        if self._last_nightly_day == day:
            return False
        configured = datetime.strptime(
            self._cfg.dreaming.nightly_time, "%H:%M"
        ).time()
        target = datetime.combine(now.date(), configured).replace(
            tzinfo=now.tzinfo or UTC
        )
        previous = self._last_poll_at
        if now < target or (previous is not None and previous >= target):
            return False
        if pending_threads:
            await dreaming.run_once(now_iso=now.isoformat())
        self._last_nightly_day = day
        return True
