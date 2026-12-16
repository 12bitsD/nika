"""Live Feishu WS/CLI event bridges, cards, multimodal parsing & state sync.

Spec / Ownership:
- Reuses ~/.lark-cli/config.json appId/appSecret/owner_open_id (zero re-auth).
- Builds CardKit 2.0 JSON (collapsible steps + stop/decide buttons), parses
  card.action.trigger callbacks into unified ControlAction, parses multimodal
  IM payloads (text/post/image/file/audio+ASR/merge_forward), and syncs
  Web-originated state_sync events back to Feishu cards.
- Supports lark_oapi WS and lark-cli NDJSON event transports with owned
  third-party event-loop restoration and graceful subprocess shutdown.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import IO, TYPE_CHECKING, Any, Protocol, runtime_checkable

from nika.config import DEFAULT_LARK_CLI_CONFIG
from nika.contracts import (
    AttachmentRef,
    ControlAction,
    ControlActionKind,
    OutputEvent,
    StateSyncState,
)
from nika.core.attachments import (
    DEFAULT_ATTACHMENT_MIME_TYPE,
    AsrTranscriber,
    AttachmentStore,
)
from nika.core.progress import specialist_label
from nika.core.wish_mode import WISH_SPECIALIST
from nika.storage.db import NikaLedger

from .feishu import (
    ActionCardTransport,
    CardMeta,
    CardState,
    FeishuInboundEvent,
    FeishuTransport,
    GroupContextMessage,
    with_sync_note,
)
from .feishu import build_cardkit2_payload as build_cardkit2_payload
from .feishu_text import (
    decode_lark_message_text as _decode_text,
)
from .feishu_text import (
    parse_post_text,
    post_nodes,
)

logger = logging.getLogger(__name__)

_MAX_THREAD_CARDS = 512


def _cross_origin(origin: str) -> str:
    if not origin or origin.startswith(("feishu", "system", "handoff")):
        return ""
    return f"已由 {origin} 端"


def _short_snippet(raw: Any, limit: int = 60) -> str:
    text = str(raw or "").strip().replace("\n", " ")
    return f"{text[:limit]}…" if len(text) > limit else text


def _decision_banner(prefix: str, decision: str) -> str:
    if decision == "reject":
        return f"🚫 {prefix}拒绝，停止执行"
    return f"✅ {prefix}拍板确认，继续执行"


def _state_banner(
    state: StateSyncState,
    *,
    prefix: str,
    specialist: str,
    snippet: str,
    decision: str,
    from_specialist: str = "",
) -> str:

    if state == StateSyncState.DECIDED:
        return _decision_banner(prefix, decision)
    if state == StateSyncState.STEERED:
        tail = f"：{snippet}" if snippet else ""
        return f"💬 {prefix}插入补充指令{tail}"
    if state == StateSyncState.QUEUED:
        who = f" {specialist_label(specialist)}" if specialist else ""
        return f"⏳ 已排队：等当前任务收尾后由{who}接着处理"
    if state == StateSyncState.SWITCHED:
        target = specialist_label(specialist)
        if from_specialist:
            return (
                f"🔀 分身转交：{specialist_label(from_specialist)} → {target}"
            )
        return f"🔀 {prefix}切换对话焦点至 {target}"
    if state == StateSyncState.NOTICE:
        return f"ℹ️ {snippet}" if snippet else ""
    return {
        StateSyncState.STOPPED: f"⏹ {prefix}停止执行",
        StateSyncState.INTERRUPTED: "⚠️ 进程重启导致执行中断，可回复继续或点击下方「一键续跑」",
        StateSyncState.RESUMED: "♻️ 已从中断处恢复执行",
        StateSyncState.ARCHIVED: f"📦 {prefix}归档该话题",
    }.get(state, "")


def _next_card_state(
    state: StateSyncState, current: str, approval_id: str, *, decision: str
) -> tuple[str, str]:
    if state == StateSyncState.INTERRUPTED:
        return CardState.INTERRUPTED, ""
    if state in (StateSyncState.STOPPED, StateSyncState.ARCHIVED):
        return CardState.FINAL, ""
    if state == StateSyncState.RESUMED:
        return CardState.RUNNING, ""
    if state == StateSyncState.DECIDED:
        if decision == "reject":
            return CardState.FINAL, ""
        return CardState.RUNNING, ""
    if state in (StateSyncState.STEERED, StateSyncState.QUEUED):
        return CardState.RUNNING, ""
    if state == StateSyncState.NOTICE and current == CardState.NEED_DECISION:
        return CardState.FINAL, ""
    return current, approval_id


@dataclass(frozen=True)
class FeishuAppCredentials:
    """Loaded Feishu app credentials from ~/.lark-cli/config.json."""

    app_id: str
    app_secret: str
    owner_open_id: str = ""


def load_feishu_credentials(
    config_path: Path = DEFAULT_LARK_CLI_CONFIG,
) -> FeishuAppCredentials:
    """Load appId, appSecret, and primary user openId from lark-cli config."""
    path = config_path.expanduser()
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    apps = raw.get("apps") or []
    if not apps or not isinstance(apps[0], Mapping):
        raise ValueError(f"No app entry in {path}")
    app = apps[0]
    app_id = str(app.get("appId", "")).strip()
    app_secret = str(app.get("appSecret", "")).strip()
    if not app_id or not app_secret:
        raise ValueError(f"Missing appId/appSecret in {path}")
    users = app.get("users") or []
    owner_open_id = ""
    if users and isinstance(users[0], Mapping):
        owner_open_id = str(users[0].get("openId", "")).strip()
    return FeishuAppCredentials(
        app_id=app_id, app_secret=app_secret, owner_open_id=owner_open_id
    )


def _card_action_note(val: Mapping[str, Any], action: Mapping[str, Any]) -> str:
    raw_form = action.get("form_value")
    form_note = raw_form.get("note") if isinstance(raw_form, Mapping) else ""
    return str(val.get("note") or form_note or val.get("text") or "").strip()


def parse_lark_card_action(
    payload: Mapping[str, Any],
) -> ControlAction | None:
    """Translate a Feishu card.action.trigger callback into ControlAction."""
    event = payload.get("event")
    source_obj = event if isinstance(event, Mapping) else payload
    action = source_obj.get("action")
    if not isinstance(action, Mapping):
        return None
    val = action.get("value")
    if not isinstance(val, Mapping):
        return None
    raw_kind = str(
        val.get("action") or val.get("nika_action") or ""
    ).strip().lower()
    thread_key = str(val.get("thread_key", "")).strip()
    known = ("stop", "decide", "switch", "switch_model", "resume", "retry")
    if raw_kind not in known or not thread_key:
        return None
    op = source_obj.get("operator")
    actor_id = (
        str(op.get("open_id", "")).strip() if isinstance(op, Mapping) else ""
    )
    note = (
        str(val.get("specialist", "")).strip() or "main"
        if raw_kind == "switch_model"
        else _card_action_note(val, action)
    )
    header = payload.get("header")
    # Never fall back to the live card's message_id: the same card message
    # is patched across stop -> retry/decide states and would collide.
    event_id = _first_str(
        val.get("action_id"),
        val.get("event_id"),
        header.get("event_id") if isinstance(header, Mapping) else "",
        payload.get("event_id"),
        payload.get("callback_id"),
    )
    return ControlAction(
        action=ControlActionKind(raw_kind),
        event_id=event_id,
        thread_key=thread_key,
        source="feishu_card",
        actor_id=actor_id,
        approval_id=str(val.get("approval_id", "")).strip(),
        decision=str(val.get("decision", "")).strip(),
        text=note,
        target=str(val.get("target", "")).strip(),
    )


ResourceFetcher = Callable[[str, str], Awaitable[tuple[bytes, str, str]]]


@runtime_checkable
class RawMessageFetcher(Protocol):
    async def get_message_raw(self, message_id: str) -> Mapping[str, Any]: ...


@runtime_checkable
class MessageContextFetcher(Protocol):
    async def get_message_text(self, message_id: str) -> str: ...

    async def list_recent_group_messages(
        self,
        chat_id: str,
        *,
        exclude_message_id: str = "",
        limit: int = 6,
        owner_ids: frozenset[str] = frozenset(),
    ) -> Sequence[GroupContextMessage]: ...


def decode_lark_message_text(raw_content: str) -> str:
    return _decode_text(raw_content)


def _post_nodes(parsed: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return post_nodes(parsed)


def _parse_post_text(
    parsed: Mapping[str, Any], *, bot_open_ids: frozenset[str] = frozenset()
) -> str:
    return parse_post_text(parsed, bot_open_ids=bot_open_ids)


async def parse_feishu_multimodal_message(
    msg: Mapping[str, Any],
    *,
    actor_id: str,
    attachments: AttachmentStore | None = None,
    fetcher: ResourceFetcher | None = None,
    asr: AsrTranscriber | None = None,
    bot_open_ids: frozenset[str] = frozenset(),
) -> FeishuInboundEvent | None:
    """Parse Feishu text/post/image/file/audio/merge_forward into inbound event."""
    mid = str(msg.get("message_id", "")).strip()
    cid = str(msg.get("chat_id", "")).strip()
    if not mid or not cid or not actor_id.strip():
        return None
    msg_type = str(msg.get("message_type", "text")).strip().lower()
    raw_content = str(msg.get("content", "")).strip()
    try:
        parsed: dict[str, Any] = json.loads(raw_content) if raw_content else {}
    except ValueError:
        parsed = {"text": raw_content}
    text, saved = await _extract_media_and_text(
        msg_type,
        parsed,
        mid=mid,
        attachments=attachments,
        fetcher=fetcher,
        asr=asr,
        bot_open_ids=bot_open_ids,
    )
    tid = str(msg.get("thread_id") or "").strip()
    return FeishuInboundEvent(
        message_id=mid,
        actor_id=actor_id.strip(),
        chat_id=cid,
        thread_id=tid,
        root_message_id=str(msg.get("root_id") or "").strip(),
        chat_type=str(msg.get("chat_type") or "p2p").strip().lower(),
        text=text,
        attachments=saved,
    )


async def _maybe_transcribe(
    ref: AttachmentRef,
    attachments: AttachmentStore,
    asr: AsrTranscriber | None,
) -> tuple[str, AttachmentRef]:
    if asr is None:
        return (
            "[语音未转写：未配置语音转写（ASR），原音频已存附件，"
            "可用本地工具转写或请用户发文字]",
            ref,
        )
    try:
        transcript = await asr.transcribe(
            attachments.resolve_path(ref), ref.mime_type
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Feishu audio transcription failed: %s", exc)
        return f"[audio: {ref.filename}]", ref
    if not transcript:
        return f"[audio: {ref.filename}]", ref
    updated = AttachmentRef(
        attachment_id=ref.attachment_id,
        kind=ref.kind,
        filename=ref.filename,
        mime_type=ref.mime_type,
        size_bytes=ref.size_bytes,
        local_path=ref.local_path,
        transcript=transcript,
    )
    return transcript, updated


def _extract_non_media_text(
    msg_type: str,
    parsed: Mapping[str, Any],
    *,
    bot_open_ids: frozenset[str] = frozenset(),
) -> str | None:
    if msg_type == "text":
        return str(parsed.get("text", "")).strip()
    if msg_type == "post":
        return _parse_post_text(parsed, bot_open_ids=bot_open_ids)
    if msg_type == "merge_forward":
        return str(
            parsed.get("text")
            or (
                "[合并转发消息：飞书事件未附带子消息正文，"
                "如需读取具体条目请让用户截图或复制关键段落]"
            )
        ).strip()
    return None


async def _save_post_media(
    parsed: Mapping[str, Any],
    *,
    mid: str,
    attachments: AttachmentStore,
    fetcher: ResourceFetcher,
) -> tuple[AttachmentRef, ...]:
    saved: list[AttachmentRef] = []
    for node in _post_nodes(parsed):
        tag = str(node.get("tag", "")).strip().lower()
        if tag not in ("img", "media"):
            continue
        key_name = "image_key" if tag == "img" else "file_key"
        file_key = str(node.get(key_name, "")).strip()
        if not file_key:
            continue
        raw_bytes, filename, mime = await fetcher(mid, file_key)
        default_mime, default_name = (
            ("image/png", "image.png")
            if tag == "img"
            else (DEFAULT_ATTACHMENT_MIME_TYPE, "media.bin")
        )
        saved.append(
            attachments.save_bytes(
                mid, filename or default_name, mime or default_mime, raw_bytes
            )
        )
    return tuple(saved)


async def _extract_media_and_text(
    msg_type: str,
    parsed: Mapping[str, Any],
    *,
    mid: str,
    attachments: AttachmentStore | None,
    fetcher: ResourceFetcher | None,
    asr: AsrTranscriber | None,
    bot_open_ids: frozenset[str] = frozenset(),
) -> tuple[str, tuple[AttachmentRef, ...]]:
    plain = _extract_non_media_text(msg_type, parsed, bot_open_ids=bot_open_ids)
    if plain is not None:
        if msg_type != "post" or attachments is None or fetcher is None:
            return plain, ()
        saved = await _save_post_media(
            parsed, mid=mid, attachments=attachments, fetcher=fetcher
        )
        return plain, saved
    return await _save_standalone_media(
        msg_type,
        parsed,
        mid=mid,
        attachments=attachments,
        fetcher=fetcher,
        asr=asr,
    )


_STANDALONE_MEDIA_MAP: Mapping[str, tuple[str, str, str]] = MappingProxyType(
    {
        "image": ("image_key", "image/png", "image.png"),
        "sticker": ("file_key", "image/png", "sticker.png"),
        "file": ("file_key", DEFAULT_ATTACHMENT_MIME_TYPE, "file.bin"),
        "audio": ("file_key", "audio/ogg", "voice.ogg"),
        "media": ("file_key", "video/mp4", "video.mp4"),
    }
)
_MEDIA_LABELS: Mapping[str, str] = MappingProxyType(
    {"media": "视频", "sticker": "表情包图片"}
)


def _media_filename(
    parsed: Mapping[str, Any], fetched: str, fallback: str
) -> str:
    declared = str(parsed.get("file_name") or "").strip()
    return declared or fetched or fallback


async def _save_standalone_media(
    msg_type: str,
    parsed: Mapping[str, Any],
    *,
    mid: str,
    attachments: AttachmentStore | None,
    fetcher: ResourceFetcher | None,
    asr: AsrTranscriber | None,
) -> tuple[str, tuple[AttachmentRef, ...]]:
    entry = _STANDALONE_MEDIA_MAP.get(msg_type)
    if entry is None:
        return f"[不支持的消息类型: {msg_type}]", ()
    key_name, default_mime, default_name = entry
    file_key = str(parsed.get(key_name, "")).strip()
    if attachments is None or fetcher is None or not file_key:
        return f"[{msg_type}:{file_key or 'empty'}]", ()
    raw_bytes, fetched_name, mime = await fetcher(mid, file_key)
    real_name = _media_filename(parsed, fetched_name, default_name)
    ref = attachments.save_bytes(
        mid, real_name, mime or default_mime, raw_bytes
    )
    if msg_type == "audio":
        text, updated = await _maybe_transcribe(ref, attachments, asr)
        return text, (updated,)
    label = _MEDIA_LABELS.get(msg_type, msg_type)
    return f"[{label}: {ref.filename}]", (ref,)


class FeishuStateSyncListener:
    """Syncs non-Feishu ControlAction state_sync events back to Feishu cards."""

    def __init__(
        self,
        *,
        bus: OutputEventBus,
        transport: FeishuTransport,
        ledger: NikaLedger | None = None,
        hidden_roles: frozenset[str] = frozenset({WISH_SPECIALIST}),
    ) -> None:
        self._bus = bus
        self._transport = transport
        self._hidden_roles = hidden_roles | {WISH_SPECIALIST}
        bus_ledger = getattr(bus, "_ledger", None)
        self._ledger = ledger or (
            bus_ledger if isinstance(bus_ledger, NikaLedger) else None
        )
        self._thread_cards: dict[str, str] = {}
        self._views: dict[str, tuple[str, str, CardMeta]] = {}
        self._notes: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None

    def register_card(self, thread_key: str, card_id: str) -> None:
        """Associate an active Feishu card_id with a thread_key for sync."""
        key = thread_key.strip()
        card = card_id.strip()
        if not key or not card:
            return
        if self._thread_cards.get(key) != card:
            self._notes.pop(key, None)
        self._thread_cards.pop(key, None)
        self._thread_cards[key] = card
        while len(self._thread_cards) > _MAX_THREAD_CARDS:
            oldest = next(iter(self._thread_cards))
            self._thread_cards.pop(oldest)

    def note_for(self, thread_key: str) -> str:
        return self._notes.get(thread_key, "")

    def clear_note(self, thread_key: str) -> None:
        self._notes.pop(thread_key, None)

    def is_terminal(self, thread_key: str, card_id: str) -> bool:
        view = self._views.get(thread_key)
        return (
            view is not None
            and view[0] == card_id
            and view[2].state
            in (CardState.FINAL, CardState.ERROR, CardState.INTERRUPTED)
        )

    def record_view(
        self, thread_key: str, card_id: str, text: str, meta: CardMeta
    ) -> None:
        key = thread_key.strip()
        if not key or not card_id.strip():
            return
        self._views[key] = (card_id, text, meta)
        if len(self._views) > _MAX_THREAD_CARDS:
            self._views.pop(next(iter(self._views)))

    def _banner_for(self, event: OutputEvent, state: StateSyncState) -> str:
        origin = str(event.payload.get("source", ""))
        prefix = _cross_origin(origin) or "已"
        snippet = _short_snippet(event.payload.get("text", ""))
        specialist = str(
            event.payload.get("specialist") or event.specialist or ""
        ).strip()
        decision = str(event.payload.get("decision", "")).strip().lower()
        from_spec = str(event.payload.get("from_specialist", "")).strip()
        return _state_banner(
            state,
            prefix=prefix,
            specialist=specialist,
            snippet=snippet,
            decision=decision,
            from_specialist=from_spec,
        )

    async def _ledger_roster(
        self, tk: str
    ) -> list[tuple[str, str, bool]]:
        assert self._ledger is not None
        focus = await self._ledger.get_focus_specialist(tk)
        return [
            (str(t.specialist), t.status.value, str(t.specialist) == focus)
            for t in await self._ledger.get_card_agents(tk)
            if str(t.specialist) not in self._hidden_roles
        ]

    async def _roster_for(
        self, tk: str, prev: CardMeta, state: StateSyncState, target: str
    ) -> list[tuple[str, str, bool]]:
        if self._ledger is not None:
            roster = await self._ledger_roster(tk)
            return roster or list(prev.agents)
        if state == StateSyncState.SWITCHED:
            return [(s, st, s == target) for s, st, _ in prev.agents]
        return list(prev.agents)

    async def _body_for(
        self, tk: str, card_id: str, task_id: str
    ) -> str:
        cached = self._views.get(tk)
        if cached is not None and cached[0] == card_id and cached[1]:
            return cached[1]
        if self._ledger is not None:
            task = await self._ledger.get_task(task_id)
            if task is not None:
                return task.summary or "⏳ 任务执行中…"
        return "…"

    async def _resolve_view(
        self, event: OutputEvent, card_id: str, state: StateSyncState
    ) -> tuple[str, CardMeta]:
        tk = event.thread_key
        cached = self._views.get(tk)
        prev = (
            cached[2]
            if cached is not None and cached[0] == card_id
            else CardMeta(thread_key=tk)
        )
        body = await self._body_for(tk, card_id, event.task_id)
        target = str(event.payload.get("specialist", ""))
        agents = await self._roster_for(tk, prev, state, target)
        card_state, approval_id = _next_card_state(
            state,
            prev.state or CardState.RUNNING,
            prev.approval_id,
            decision=str(event.payload.get("decision", "")).lower(),
        )
        return body, CardMeta(
            thread_key=tk,
            state=card_state,
            approval_id=approval_id,
            agents=agents,
            steps=prev.steps,
            footer=prev.footer,
            panels=prev.panels,
        )

    async def handle_event(self, event: OutputEvent) -> bool:
        """Patch the bound Feishu card preserving body and interactive controls."""
        if event.kind != "state_sync":
            return False
        try:
            state = StateSyncState(str(event.payload.get("state", "")))
        except ValueError:
            return False
        banner = self._banner_for(event, state)
        if not banner:
            return False
        tk = event.thread_key
        self._notes[tk] = banner
        if len(self._notes) > _MAX_THREAD_CARDS:
            self._notes.pop(next(iter(self._notes)))
        card_id = await self._card_id_for_event(event)
        if not card_id:
            return False
        body, meta = await self._resolve_view(event, card_id, state)
        rendered = with_sync_note(body, banner)
        if isinstance(self._transport, ActionCardTransport):
            await self._transport.patch_action_card(
                card_id, rendered, meta=meta
            )
        else:
            await self._transport.patch_card(card_id, rendered)
        self.record_view(tk, card_id, body, meta)
        if state == StateSyncState.ARCHIVED:
            self._thread_cards.pop(tk, None)
            self._views.pop(tk, None)
        return True

    async def _card_id_for_event(self, event: OutputEvent) -> str:
        registered = self._thread_cards.get(event.thread_key, "")
        if registered:
            return registered
        if self._ledger is None:
            return ""
        task_id = event.task_id
        if not task_id:
            thread = await self._ledger.get_thread(event.thread_key)
            task_id = (
                (thread.active_task_id or thread.last_task_id or "")
                if thread is not None
                else ""
            )
        if not task_id:
            return ""
        task = await self._ledger.get_task(task_id)
        card_id = task.live_card_id if task is not None else None
        if card_id:
            self.register_card(event.thread_key, card_id)
            return card_id
        return ""

    def start(self) -> None:
        """Start background subscription to global OutputEventBus."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        async with self._bus.subscribe(None) as queue:
            while True:
                ev = await queue.get()
                try:
                    await self.handle_event(ev)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Feishu card state_sync failed: %s", exc)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None


def _dispatch_bridge_callback(
    main_loop: asyncio.AbstractEventLoop,
    coro_fn: Callable[[Mapping[str, Any]], Awaitable[None]],
    payload: Mapping[str, Any],
    *,
    label: str,
) -> None:
    async def _run() -> None:
        await coro_fn(payload)

    future = asyncio.run_coroutine_threadsafe(_run(), main_loop)

    def _log_exception(fut: Future[None]) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            logger.error("%s callback failed: %s", label, exc)

    future.add_done_callback(_log_exception)


def _join_bridge_thread(
    thread: threading.Thread | None, label: str
) -> threading.Thread | None:
    if (
        thread is not None
        and thread.is_alive()
        and thread is not threading.current_thread()
    ):
        thread.join(timeout=5.0)
        if thread.is_alive():
            logger.warning("%s did not stop within 5 seconds", label)
    return thread if thread is not None and thread.is_alive() else None


class FeishuWsBridge:
    """Runs lark_oapi.ws.Client in a dedicated thread bridged to main loop."""

    def __init__(
        self,
        *,
        credentials: FeishuAppCredentials,
        on_message: Callable[[Mapping[str, Any]], Awaitable[None]],
        on_card_action: Callable[[Mapping[str, Any]], Awaitable[None]],
    ) -> None:
        self._creds = credentials
        self._on_message = on_message
        self._on_card_action = on_card_action
        self._thread: threading.Thread | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._stop_event = threading.Event()
        self._previous_ws_loop: asyncio.AbstractEventLoop | None = None
        self.connected = False

    def start(self, main_loop: asyncio.AbstractEventLoop) -> None:
        """Launch background daemon thread owning an isolated WS event loop."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._thread_main,
            args=(main_loop,),
            name="nika-feishu-ws",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Signal the WS worker thread to shut down and join it briefly."""
        self._stop_event.set()
        self.connected = False
        ws_loop = self._ws_loop
        if ws_loop is not None and ws_loop.is_running():
            with suppress(RuntimeError):
                ws_loop.call_soon_threadsafe(ws_loop.stop)
        self._thread = _join_bridge_thread(self._thread, "Feishu WS worker")

    def _thread_main(self, main_loop: asyncio.AbstractEventLoop) -> None:
        import lark_oapi as lark
        import lark_oapi.ws.client as ws_mod

        def _dispatch(
            coro_fn: Callable[[Mapping[str, Any]], Awaitable[None]], raw: Any
        ) -> None:
            try:
                payload = json.loads(lark.JSON.marshal(raw))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to decode Feishu WS event: %s", exc)
                return
            if isinstance(payload, Mapping):
                _dispatch_bridge_callback(
                    main_loop, coro_fn, payload, label="Feishu WS"
                )

        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(
                lambda d: _dispatch(self._on_message, d)
            )
            .register_p2_card_action_trigger(
                lambda d: _dispatch(self._on_card_action, d)
            )
            .build()
        )
        ws_loop = asyncio.new_event_loop()
        self._ws_loop = ws_loop
        asyncio.set_event_loop(ws_loop)
        self._previous_ws_loop = ws_mod.loop
        ws_mod.loop = ws_loop
        client = lark.ws.Client(
            self._creds.app_id,
            self._creds.app_secret,
            event_handler=handler,
            log_level=lark.LogLevel.WARNING,
        )
        self.connected = True
        try:
            client.start()
        finally:
            self.connected = False
            if ws_mod.loop is ws_loop:
                ws_mod.loop = self._previous_ws_loop
            self._previous_ws_loop = None
            if not ws_loop.is_closed():
                ws_loop.close()
            self._ws_loop = None


_CLI_MESSAGE_EVENT_KEY = "im.message.receive_v1"
_CLI_CARD_EVENT_KEY = "card.action.trigger"
CliEventProcessFactory = Callable[[str], subprocess.Popen[str]]


def _start_lark_cli_event_process(event_key: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["lark-cli", "event", "consume", event_key, "--as", "bot"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _normalize_cli_content(msg_type: str, raw_content: Any) -> str:
    del msg_type
    if not isinstance(raw_content, str):
        return json.dumps(raw_content, ensure_ascii=False)
    try:
        parsed = json.loads(raw_content)
    except ValueError:
        return json.dumps({"text": raw_content}, ensure_ascii=False)
    if isinstance(parsed, Mapping) and any(
        k in parsed for k in ("text", "content", "image_key", "file_key")
    ):
        return raw_content
    return json.dumps({"text": raw_content}, ensure_ascii=False)


def _normalize_lark_cli_message(
    payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    message_id = str(payload.get("message_id", "")).strip()
    chat_id = str(payload.get("chat_id", "")).strip()
    sender_id = str(payload.get("sender_id", "")).strip()
    if not message_id or not chat_id or not sender_id:
        return None
    msg_type = str(
        payload.get("message_type") or payload.get("msg_type") or "text"
    ).strip()
    content = _normalize_cli_content(msg_type, payload.get("content", ""))
    return {
        "event": {
            "sender": {"sender_id": {"open_id": sender_id}},
            "message": {
                "message_id": message_id,
                "chat_id": chat_id,
                "thread_id": str(payload.get("thread_id", "")),
                "root_id": str(
                    payload.get("root_id")
                    or payload.get("root_message_id")
                    or ""
                ),
                "parent_id": str(
                    payload.get("reply_to") or payload.get("parent_id") or ""
                ),
                "chat_type": str(payload.get("chat_type", "p2p")),
                "message_type": msg_type,
                "content": content,
            },
        }
    }


def _decode_json_mapping(raw: Any) -> Mapping[str, Any]:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    return {}


def _normalize_lark_cli_card_action(
    payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    actor_id = str(payload.get("operator_id", "")).strip()
    raw_value = _decode_json_mapping(payload.get("action_value", {}))
    if not actor_id or not raw_value:
        return None
    form_value = _decode_json_mapping(payload.get("form_value"))
    event_id = _first_str(
        raw_value.get("action_id"),
        payload.get("event_id"),
        payload.get("callback_id"),
    )
    return {
        "header": {"event_id": event_id},
        "event": {
            "operator": {"open_id": actor_id},
            "action": {
                "value": dict(raw_value),
                "form_value": dict(form_value),
                "name": str(payload.get("action_name", "")),
            },
        },
    }


def _first_str(*values: Any) -> str:
    for val in values:
        text = str(val or "").strip()
        if text:
            return text
    return ""


def _merge_cli_raw_message(
    msg: Mapping[str, Any], raw: Mapping[str, Any], msg_type: str
) -> dict[str, str]:
    raw_body = raw.get("body")
    body: Mapping[str, Any] = raw_body if isinstance(raw_body, Mapping) else {}
    return {
        "message_id": str(msg.get("message_id", "")),
        "chat_id": _first_str(msg.get("chat_id"), raw.get("chat_id")),
        "chat_type": _first_str(
            msg.get("chat_type"), raw.get("chat_type"), "p2p"
        ),
        "root_id": _first_str(msg.get("root_id"), raw.get("root_id")),
        "parent_id": _first_str(msg.get("parent_id"), raw.get("parent_id")),
        "thread_id": _first_str(msg.get("thread_id"), raw.get("thread_id")),
        "message_type": _first_str(raw.get("msg_type"), msg_type),
        "content": str(body.get("content", "")),
    }


async def _recover_cli_media(
    msg: Mapping[str, Any],
    msg_type: str,
    *,
    actor_id: str,
    transport: RawMessageFetcher,
    attachments: AttachmentStore | None,
    fetcher: ResourceFetcher | None,
    asr: AsrTranscriber | None,
) -> FeishuInboundEvent | None:
    mid = str(msg.get("message_id", "")).strip()
    try:
        raw = await transport.get_message_raw(mid)
        hydrated = _merge_cli_raw_message(msg, raw, msg_type)
    except Exception as exc:  # noqa: BLE001
        logger.debug("CLI raw message recovery skipped for %s: %s", mid, exc)
        return None
    if not hydrated["content"]:
        return None
    return await parse_feishu_multimodal_message(
        hydrated,
        actor_id=actor_id,
        attachments=attachments,
        fetcher=fetcher,
        asr=asr,
    )


async def parse_cli_inbound_with_transport(
    msg: Mapping[str, Any],
    *,
    actor_id: str,
    transport: Any,
    attachments: AttachmentStore | None = None,
    asr: AsrTranscriber | None = None,
) -> FeishuInboundEvent | None:
    """Recover real post/media resource keys for pre-rendered lark-cli events."""
    mid = str(msg.get("message_id", "")).strip()
    msg_type = str(msg.get("message_type", "text")).strip().lower()
    fetcher = getattr(transport, "fetch_resource", None)
    if msg_type != "text" and mid and isinstance(transport, RawMessageFetcher):
        recovered = await _recover_cli_media(
            msg,
            msg_type,
            actor_id=actor_id,
            transport=transport,
            attachments=attachments,
            fetcher=fetcher,
            asr=asr,
        )
        if recovered is not None:
            return recovered
    return await parse_feishu_multimodal_message(
        msg,
        actor_id=actor_id,
        attachments=attachments,
        fetcher=fetcher,
        asr=asr,
    )


def _read_cli_stream(stream: IO[str], on_line: Callable[[str], None]) -> None:
    for line in stream:
        stripped = line.strip()
        if stripped:
            on_line(stripped)


def _dispatch_cli_callback(
    main_loop: asyncio.AbstractEventLoop,
    coro_fn: Callable[[Mapping[str, Any]], Awaitable[None]],
    payload: Mapping[str, Any],
) -> None:
    _dispatch_bridge_callback(
        main_loop, coro_fn, payload, label="Feishu CLI event"
    )


class FeishuCliEventBridge:
    """Bridge lark-cli's two NDJSON event consumers into the main event loop."""

    def __init__(
        self,
        *,
        on_message: Callable[[Mapping[str, Any]], Awaitable[None]],
        on_card_action: Callable[[Mapping[str, Any]], Awaitable[None]],
        process_factory: CliEventProcessFactory = _start_lark_cli_event_process,
    ) -> None:
        self._on_message = on_message
        self._on_card_action = on_card_action
        self._process_factory = process_factory
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._process_lock = threading.Lock()
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self.connected = False
        self.card_actions_ready = False

    def start(self, main_loop: asyncio.AbstractEventLoop) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.card_actions_ready = False
        self._thread = threading.Thread(
            target=self._thread_main,
            args=(main_loop,),
            name="nika-feishu-cli-events",
            daemon=True,
        )
        self._thread.start()

    def _close_process_inputs(self) -> None:
        with self._process_lock:
            processes = tuple(self._processes.values())
        for process in processes:
            if process.stdin is not None:
                with suppress(OSError, ValueError):
                    process.stdin.close()

    def stop(self) -> None:
        self._stop_event.set()
        self.connected = False
        self._close_process_inputs()
        self._thread = _join_bridge_thread(
            self._thread, "Feishu CLI event workers"
        )

    @staticmethod
    def _start_reader(stream: IO[str], on_line: Callable[[str], None]) -> None:
        threading.Thread(
            target=_read_cli_stream,
            args=(stream, on_line),
            name="nika-feishu-cli-stream",
            daemon=True,
        ).start()

    def _start_event_readers(
        self,
        event_key: str,
        process: subprocess.Popen[str],
        main_loop: asyncio.AbstractEventLoop,
        ready: threading.Event,
    ) -> None:
        assert process.stdout is not None and process.stderr is not None

        def _on_stderr(line: str) -> None:
            if line.startswith(f"[event] ready event_key={event_key}"):
                ready.set()
            else:
                logger.debug("lark-cli %s stderr: %s", event_key, line)

        def _on_stdout(line: str) -> None:
            try:
                payload = json.loads(line)
            except ValueError:
                logger.warning("Invalid lark-cli %s event JSON", event_key)
                return
            if not isinstance(payload, Mapping):
                return
            normalized = (
                _normalize_lark_cli_message(payload)
                if event_key == _CLI_MESSAGE_EVENT_KEY
                else _normalize_lark_cli_card_action(payload)
            )
            if normalized is None:
                return
            callback = (
                self._on_message
                if event_key == _CLI_MESSAGE_EVENT_KEY
                else self._on_card_action
            )
            _dispatch_cli_callback(main_loop, callback, normalized)

        self._start_reader(process.stderr, _on_stderr)
        self._start_reader(process.stdout, _on_stdout)

    @staticmethod
    def _any_process_exited(
        processes: Mapping[str, subprocess.Popen[str]],
    ) -> bool:
        return any(process.poll() is not None for process in processes.values())

    def _all_settled(
        self,
        processes: Mapping[str, subprocess.Popen[str]],
        ready: Mapping[str, threading.Event],
    ) -> bool:
        return all(
            ready[key].is_set() or proc.poll() is not None
            for key, proc in processes.items()
        )

    def _wait_until_ready(
        self,
        processes: Mapping[str, subprocess.Popen[str]],
        ready: Mapping[str, threading.Event],
    ) -> dict[str, subprocess.Popen[str]]:
        while not self._stop_event.is_set() and not self._all_settled(
            processes, ready
        ):
            self._stop_event.wait(0.05)
        alive = {
            key: proc
            for key, proc in processes.items()
            if proc.poll() is None and ready[key].is_set()
        }
        for key, proc in processes.items():
            if key not in alive:
                logger.warning(
                    "lark-cli %s unavailable (exit=%s); running degraded "
                    "(check Feishu console event/callback subscription)",
                    key,
                    proc.poll(),
                )
        return alive

    def _wait_for_process_exit(
        self, processes: Mapping[str, subprocess.Popen[str]]
    ) -> None:
        while not self._stop_event.is_set():
            if self._any_process_exited(processes):
                return
            self._stop_event.wait(0.1)

    def _shutdown_processes(
        self, processes: Mapping[str, subprocess.Popen[str]]
    ) -> None:
        self._close_process_inputs()
        for process in processes.values():
            try:
                process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                process.terminate()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5.0)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    with suppress(OSError, ValueError):
                        stream.close()

    def _thread_main(self, main_loop: asyncio.AbstractEventLoop) -> None:
        processes: dict[str, subprocess.Popen[str]] = {}
        ready = {
            _CLI_MESSAGE_EVENT_KEY: threading.Event(),
            _CLI_CARD_EVENT_KEY: threading.Event(),
        }
        try:
            with self._process_lock:
                self._processes = processes
            for event_key in ready:
                processes[event_key] = self._process_factory(event_key)
            for event_key, process in processes.items():
                self._start_event_readers(
                    event_key, process, main_loop, ready[event_key]
                )
            alive = self._wait_until_ready(processes, ready)
            self.card_actions_ready = _CLI_CARD_EVENT_KEY in alive
            msg_ready = _CLI_MESSAGE_EVENT_KEY in alive
            self.connected = msg_ready and not self._stop_event.is_set()
            if self.connected:
                msg_proc = alive[_CLI_MESSAGE_EVENT_KEY]
                self._wait_for_process_exit({_CLI_MESSAGE_EVENT_KEY: msg_proc})
        finally:
            self.connected = False
            self.card_actions_ready = False
            self._shutdown_processes(processes)
            with self._process_lock:
                self._processes = {}


if TYPE_CHECKING:
    from nika.runtime.events import OutputEventBus
