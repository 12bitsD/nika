"""Debounce rapid Feishu text/media bursts into a single coherent turn."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from typing import Any

from .feishu import FeishuInboundEvent


@dataclass
class _BurstBucket:
    event: FeishuInboundEvent
    count: int
    timer: asyncio.TimerHandle


def _session_key(ev: FeishuInboundEvent) -> tuple[str, str, str]:
    return (ev.actor_id, ev.chat_id, ev.thread_id)


def _should_bypass(ev: FeishuInboundEvent) -> bool:
    return bool(ev.comment_id) or ev.text.strip().startswith("/")


def _merge_event(
    prev: FeishuInboundEvent, nxt: FeishuInboundEvent
) -> FeishuInboundEvent:
    text = "\n".join(p for p in (prev.text.strip(), nxt.text.strip()) if p)
    seen = {a.attachment_id for a in prev.attachments}
    extra_atts = tuple(
        a for a in nxt.attachments if a.attachment_id not in seen
    )
    return replace(
        prev,
        message_id=nxt.message_id or prev.message_id,
        text=text,
        attachments=(*prev.attachments, *extra_atts),
    )


class FeishuBurstBatcher:
    """Merge rapid messages from the same chat/thread within a quiet window."""

    def __init__(
        self,
        handler: Callable[[FeishuInboundEvent], Coroutine[Any, Any, Any]],
        *,
        window_ms: int = 800,
        max_messages: int = 8,
        max_chars: int = 4000,
    ) -> None:
        self._handler = handler
        self._window_s = max(0, window_ms) / 1000.0
        self._max_messages = max(1, max_messages)
        self._max_chars = max(1, max_chars)
        self._buckets: dict[tuple[str, str, str], _BurstBucket] = {}
        self._pending: set[asyncio.Task[Any]] = set()

    def _track(self, coro: Coroutine[Any, Any, Any]) -> None:
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    def _pop(self, key: tuple[str, str, str]) -> FeishuInboundEvent | None:
        bucket = self._buckets.pop(key, None)
        if bucket is None:
            return None
        bucket.timer.cancel()
        return bucket.event

    def _schedule(
        self,
        key: tuple[str, str, str],
        event: FeishuInboundEvent,
        count: int,
    ) -> None:
        loop = asyncio.get_running_loop()

        def _fire() -> None:
            flushed = self._pop(key)
            if flushed is not None:
                self._track(self._handler(flushed))

        self._buckets[key] = _BurstBucket(
            event=event,
            count=count,
            timer=loop.call_later(self._window_s, _fire),
        )

    def _can_merge(self, bucket: _BurstBucket, nxt: FeishuInboundEvent) -> bool:
        if bucket.count >= self._max_messages:
            return False
        merged_len = len(bucket.event.text) + len(nxt.text) + 1
        return merged_len <= self._max_chars

    async def _flush_all(self) -> None:
        for key in list(self._buckets):
            flushed = self._pop(key)
            if flushed is not None:
                await self._handler(flushed)

    async def submit(self, event: FeishuInboundEvent) -> None:
        if self._window_s <= 0 or _should_bypass(event):
            await self._flush_all()
            await self._handler(event)
            return
        key = _session_key(event)
        existing = self._buckets.get(key)
        if existing is not None and self._can_merge(existing, event):
            merged = _merge_event(existing.event, event)
            existing.timer.cancel()
            self._schedule(key, merged, existing.count + 1)
            return
        await self._flush_all()
        self._schedule(key, event, 1)

    async def close(self) -> None:
        await self._flush_all()
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
