"""Live Feishu WS bridge, CardKit 2.0 builder, multimodal parsing & state sync.

Spec / Ownership:
- Reuses ~/.lark-cli/config.json appId/appSecret/owner_open_id (zero re-auth).
- Builds CardKit 2.0 JSON (collapsible steps + stop/decide buttons), parses
  card.action.trigger callbacks into unified ControlAction, parses multimodal
  IM payloads (text/post/image/file/audio+ASR/merge_forward), and syncs
  Web-originated state_sync events back to Feishu cards.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .attachments import AsrTranscriber, AttachmentStore
from .contracts import (
    AttachmentRef,
    ControlAction,
    ControlActionKind,
    OutputEvent,
)
from .events import OutputEventBus
from .feishu import FeishuInboundEvent, FeishuTransport

logger = logging.getLogger(__name__)

_MAX_THREAD_CARDS = 512


@dataclass(frozen=True)
class FeishuAppCredentials:
    """Loaded Feishu app credentials from ~/.lark-cli/config.json."""

    app_id: str
    app_secret: str
    owner_open_id: str = ""


def load_feishu_credentials(
    config_path: Path = Path("~/.lark-cli/config.json"),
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


def build_cardkit2_payload(
    body_markdown: str,
    *,
    steps: Sequence[str] = (),
    thread_key: str = "",
    state: str = "running",
    approval_id: str = "",
) -> dict[str, Any]:
    """Build a CardKit 2.0 interactive card with collapsible steps & actions."""
    elements: list[dict[str, Any]] = []
    if steps:
        elements.append(
            {
                "tag": "collapsible_panel",
                "expanded": False,
                "header": {
                    "title": {
                        "tag": "plain_text",
                        "content": f"执行步骤（{len(steps)}）",
                    }
                },
                "elements": [
                    {
                        "tag": "markdown",
                        "content": "\n".join(f"- {s}" for s in steps),
                    }
                ],
            }
        )
    elements.append({"tag": "markdown", "content": body_markdown or "…"})
    actions = _card_action_buttons(state, thread_key, approval_id)
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "body": {"elements": elements},
    }


def _card_action_buttons(
    state: str, thread_key: str, approval_id: str
) -> list[dict[str, Any]]:
    if state == "running":
        return [
            {
                "tag": "button",
                "type": "danger",
                "text": {"tag": "plain_text", "content": "停止"},
                "value": {"action": "stop", "thread_key": thread_key},
            }
        ]
    if state == "need_decision":
        return [
            {
                "tag": "button",
                "type": "primary",
                "text": {"tag": "plain_text", "content": "批准继续"},
                "value": {
                    "action": "decide",
                    "decision": "approve",
                    "approval_id": approval_id,
                    "thread_key": thread_key,
                },
            },
            {
                "tag": "button",
                "type": "danger",
                "text": {"tag": "plain_text", "content": "拒绝"},
                "value": {
                    "action": "decide",
                    "decision": "reject",
                    "approval_id": approval_id,
                    "thread_key": thread_key,
                },
            },
        ]
    return []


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
    raw_kind = str(val.get("action", "")).strip().lower()
    thread_key = str(val.get("thread_key", "")).strip()
    if raw_kind not in ("stop", "decide") or not thread_key:
        return None
    op = source_obj.get("operator")
    actor_id = (
        str(op.get("open_id", "")).strip() if isinstance(op, Mapping) else ""
    )
    return ControlAction(
        action=ControlActionKind(raw_kind),
        thread_key=thread_key,
        source="feishu_card",
        actor_id=actor_id,
        approval_id=str(val.get("approval_id", "")).strip(),
        decision=str(val.get("decision", "")).strip(),
        text=str(val.get("decision", "")).strip(),
    )


ResourceFetcher = Callable[[str, str], Awaitable[tuple[bytes, str, str]]]


def _parse_post_node(node: Mapping[str, Any]) -> str:
    tag = str(node.get("tag", "")).strip().lower()
    text = str(node.get("text", ""))
    if tag == "a":
        href = str(node.get("href", "")).strip()
        if href:
            return f"{text} ({href})" if text else href
    elif tag == "at":
        name = str(node.get("user_name") or node.get("user_id") or "").strip()
        return f"@{name}" if name else ""
    return text


def _post_nodes(parsed: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    blocks = parsed.get("content")
    if not isinstance(blocks, list):
        return []
    return [
        node
        for row in blocks
        if isinstance(row, list)
        for node in row
        if isinstance(node, Mapping)
    ]


def _parse_post_text(parsed: Mapping[str, Any]) -> str:
    blocks = parsed.get("content")
    if not isinstance(blocks, list):
        return str(parsed.get("title", "")).strip()
    parts: list[str] = []
    title = str(parsed.get("title", "")).strip()
    if title:
        parts.append(title)
    for row in blocks:
        if not isinstance(row, list):
            continue
        line = "".join(
            _parse_post_node(node) for node in row if isinstance(node, Mapping)
        ).strip()
        if line:
            parts.append(line)
    return "\n".join(parts)


async def parse_feishu_multimodal_message(
    msg: Mapping[str, Any],
    *,
    actor_id: str,
    attachments: AttachmentStore | None = None,
    fetcher: ResourceFetcher | None = None,
    asr: AsrTranscriber | None = None,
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
        return f"[audio: {ref.filename}]", ref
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
    msg_type: str, parsed: Mapping[str, Any]
) -> str | None:
    if msg_type == "text":
        return str(parsed.get("text", "")).strip()
    if msg_type == "post":
        return _parse_post_text(parsed)
    if msg_type == "merge_forward":
        return str(parsed.get("text") or "[合并转发消息]").strip()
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
            else ("application/octet-stream", "media.bin")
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
) -> tuple[str, tuple[AttachmentRef, ...]]:
    plain = _extract_non_media_text(msg_type, parsed)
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


async def _save_standalone_media(
    msg_type: str,
    parsed: Mapping[str, Any],
    *,
    mid: str,
    attachments: AttachmentStore | None,
    fetcher: ResourceFetcher | None,
    asr: AsrTranscriber | None,
) -> tuple[str, tuple[AttachmentRef, ...]]:
    key_map = {
        "image": ("image_key", "image/png", "image.png"),
        "file": ("file_key", "application/octet-stream", "file.bin"),
        "audio": ("file_key", "audio/ogg", "voice.ogg"),
    }
    entry = key_map.get(msg_type)
    if entry is None:
        return f"[不支持的消息类型: {msg_type}]", ()
    key_name, default_mime, default_name = entry
    file_key = str(parsed.get(key_name, "")).strip()
    if not file_key or attachments is None or fetcher is None:
        return f"[{msg_type}:{file_key or 'empty'}]", ()
    raw_bytes, filename, mime = await fetcher(mid, file_key)
    ref = attachments.save_bytes(
        mid, filename or default_name, mime or default_mime, raw_bytes
    )
    if msg_type == "audio":
        text, updated = await _maybe_transcribe(ref, attachments, asr)
        return text, (updated,)
    return f"[{msg_type}: {ref.filename}]", (ref,)


class FeishuStateSyncListener:
    """Syncs non-Feishu ControlAction state_sync events back to Feishu cards."""

    def __init__(
        self,
        *,
        bus: OutputEventBus,
        transport: FeishuTransport,
    ) -> None:
        self._bus = bus
        self._transport = transport
        self._thread_cards: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None

    def register_card(self, thread_key: str, card_id: str) -> None:
        """Associate an active Feishu card_id with a thread_key for sync."""
        key = thread_key.strip()
        card = card_id.strip()
        if not key or not card:
            return
        self._thread_cards.pop(key, None)
        self._thread_cards[key] = card
        while len(self._thread_cards) > _MAX_THREAD_CARDS:
            oldest = next(iter(self._thread_cards))
            self._thread_cards.pop(oldest)

    async def handle_event(self, event: OutputEvent) -> bool:
        """Patch the bound Feishu card when another channel mutates state."""
        if event.kind != "state_sync":
            return False
        origin = str(event.payload.get("source", ""))
        if origin.startswith("feishu"):
            return False
        card_id = self._thread_cards.get(event.thread_key)
        if not card_id:
            return False
        state = str(event.payload.get("state", ""))
        banner = {
            "stopped": f"⏹ 已由 {origin} 端停止执行",
            "decided": f"✅ 已由 {origin} 端拍板确认，继续执行",
            "steered": f"💬 已由 {origin} 端插入补充指令",
            "interrupted": "⚠️ 进程重启导致执行中断，可回复继续或一键续跑",
            "archived": f"📦 已由 {origin} 端归档",
        }.get(state)
        if not banner:
            return False
        await self._transport.patch_card(card_id, banner)
        if state in ("archived", "stopped"):
            self._thread_cards.pop(event.thread_key, None)
        return True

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
        thread = self._thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=5.0)
            if thread.is_alive():
                logger.warning("Feishu WS worker did not stop within 5 seconds")
        if thread is not None and not thread.is_alive():
            self._thread = None

    def _thread_main(self, main_loop: asyncio.AbstractEventLoop) -> None:
        import lark_oapi as lark  # type: ignore[import-untyped]
        import lark_oapi.ws.client as ws_mod  # type: ignore[import-untyped]

        def _dispatch(
            coro_fn: Callable[[Mapping[str, Any]], Awaitable[None]], raw: Any
        ) -> None:
            try:
                payload = json.loads(lark.JSON.marshal(raw))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to decode Feishu WS event: %s", exc)
                return
            if isinstance(payload, Mapping):
                async def _run_cb(p: Mapping[str, Any]) -> None:
                    await coro_fn(p)

                future = asyncio.run_coroutine_threadsafe(
                    _run_cb(payload), main_loop
                )

                def _log_callback_exception(fut: Future[None]) -> None:
                    if fut.cancelled():
                        return
                    exc = fut.exception()
                    if exc is not None:
                        logger.error("Feishu WS callback failed: %s", exc)

                future.add_done_callback(_log_callback_exception)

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
            if not ws_loop.is_closed():
                ws_loop.close()
            self._ws_loop = None
