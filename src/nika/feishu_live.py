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
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .attachments import (
    DEFAULT_ATTACHMENT_MIME_TYPE,
    AsrTranscriber,
    AttachmentStore,
)
from .config import DEFAULT_LARK_CLI_CONFIG
from .contracts import (
    AttachmentRef,
    ControlAction,
    ControlActionKind,
    OutputEvent,
    StateSyncState,
)
from .db import NikaLedger
from .events import OutputEventBus
from .feishu import FeishuInboundEvent, FeishuTransport
from .feishu import build_cardkit2_payload as build_cardkit2_payload

logger = logging.getLogger(__name__)

_MAX_THREAD_CARDS = 512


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
    if raw_kind not in ("stop", "decide", "switch") or not thread_key:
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
        target=str(val.get("target", "")).strip(),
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
        "file": ("file_key", DEFAULT_ATTACHMENT_MIME_TYPE, "file.bin"),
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
        ledger: NikaLedger | None = None,
    ) -> None:
        self._bus = bus
        self._transport = transport
        bus_ledger = getattr(bus, "_ledger", None)
        self._ledger = ledger or (
            bus_ledger if isinstance(bus_ledger, NikaLedger) else None
        )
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

    async def handle_event(self, event: OutputEvent) -> bool:
        """Patch the bound Feishu card when another channel mutates state."""
        if event.kind != "state_sync":
            return False
        origin = str(event.payload.get("source", ""))
        if origin.startswith("feishu"):
            return False
        card_id = await self._card_id_for_event(event)
        if not card_id:
            return False
        try:
            state = StateSyncState(str(event.payload.get("state", "")))
        except ValueError:
            return False
        banner = {
            StateSyncState.STOPPED: f"⏹ 已由 {origin} 端停止执行",
            StateSyncState.DECIDED: f"✅ 已由 {origin} 端拍板确认，继续执行",
            StateSyncState.STEERED: f"💬 已由 {origin} 端插入补充指令",
            StateSyncState.INTERRUPTED: (
                "⚠️ 进程重启导致执行中断，可回复继续或一键续跑"
            ),
            StateSyncState.ARCHIVED: f"📦 已由 {origin} 端归档",
        }.get(state)
        if not banner:
            return False
        await self._transport.patch_card(card_id, banner)
        if state in (StateSyncState.ARCHIVED, StateSyncState.STOPPED):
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


def _normalize_lark_cli_message(
    payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    message_id = str(payload.get("message_id", "")).strip()
    chat_id = str(payload.get("chat_id", "")).strip()
    sender_id = str(payload.get("sender_id", "")).strip()
    if not message_id or not chat_id or not sender_id:
        return None
    raw_content = payload.get("content", "")
    text = (
        raw_content
        if isinstance(raw_content, str)
        else json.dumps(raw_content, ensure_ascii=False)
    )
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
                "chat_type": str(payload.get("chat_type", "p2p")),
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        }
    }


def _normalize_lark_cli_card_action(
    payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    actor_id = str(payload.get("operator_id", "")).strip()
    raw_value = payload.get("action_value", {})
    if isinstance(raw_value, str):
        try:
            raw_value = json.loads(raw_value)
        except ValueError:
            return None
    if not actor_id or not isinstance(raw_value, Mapping):
        return None
    return {
        "event": {
            "operator": {"open_id": actor_id},
            "action": {"value": dict(raw_value)},
        }
    }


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
    async def _run() -> None:
        await coro_fn(payload)

    future = asyncio.run_coroutine_threadsafe(_run(), main_loop)

    def _log_exception(fut: Future[None]) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            logger.error("Feishu CLI event callback failed: %s", exc)

    future.add_done_callback(_log_exception)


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

    def start(self, main_loop: asyncio.AbstractEventLoop) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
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
        thread = self._thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=5.0)
            if thread.is_alive():
                logger.warning(
                    "Feishu CLI event workers did not stop within 5 seconds"
                )
        if thread is not None and not thread.is_alive():
            self._thread = None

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

    def _wait_until_ready(
        self,
        processes: Mapping[str, subprocess.Popen[str]],
        ready: Mapping[str, threading.Event],
    ) -> bool:
        while not self._stop_event.is_set() and not all(
            event.is_set() for event in ready.values()
        ):
            if self._any_process_exited(processes):
                return False
            self._stop_event.wait(0.05)
        return not self._stop_event.is_set()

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
            self.connected = self._wait_until_ready(processes, ready)
            if self.connected:
                self._wait_for_process_exit(processes)
        finally:
            self.connected = False
            self._shutdown_processes(processes)
            with self._process_lock:
                self._processes = {}
