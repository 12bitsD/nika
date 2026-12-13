"""`/btw` ephemeral read-only side-channel Q&A (#26).

Runs a one-shot `AgentLoop` on nextloop's `InMemoryEventStore` with a frozen
read-only tool view + resident fail-closed guard hook. Never writes threads,
tasks, session_events, output_events, search_docs, or the main event bus.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from nextloop import (
    AgentLoop,
    Completed,
    Event,
    FinalMessage,
    InMemoryEventStore,
    LoopConfig,
    ModelProvider,
    PreviewEvent,
    PreviewKind,
    ToolCall,
    ToolEffect,
    ToolOutcome,
    ToolRuntime,
    ToolSpec,
    TurnContext,
    TurnStatus,
    ValidatedCall,
    ValidationIssue,
    new_id,
)
from nextloop import ToolCall as NextToolCall
from nextloop.execute.result_read import with_result_reads

from .contracts import SessionIdentity, TaskKind
from .error_view import redact_display_text
from .models import USAGE_CONTEXT, USAGE_LINEAGE
from .plan_mode import check_readonly_bash, classify_plan_bash
from .redaction import redact_secrets
from .tools import NikaToolRuntime, PreToolHook
from .wish_mode import render_context_snapshot

if TYPE_CHECKING:
    from .db import NikaLedger

logger = logging.getLogger(__name__)

BTW_CONTEXT_MAX_CHARS = 4_000
BTW_CONTEXT_MAX_BYTES = 12_288
BTW_MAX_QUESTION_CHARS = 16_000
BTW_MAX_PER_THREAD = 2
BTW_MAX_GLOBAL = 4

BTW_ALLOWED_TOOLS = frozenset(
    {
        "read",
        "grep",
        "bash",
        "wiki",
        "wiki_locate",
        "wiki_read",
        "read_tool_result",
    }
)
BTW_FORBIDDEN_TOOLS = frozenset(
    {
        "write",
        "edit",
        "git_host_push",
        "dispatch_task",
        "dispatch_tasks",
        "message_peer",
        "consult_peer",
        "report_task",
        "submit_plan",
        "team_ctl",
        "session_ctl",
        "pocket",
        "schedule_ctl",
        "watch_ctl",
        "skill_manage",
        "skill_view",
        "tool_admin",
        "tool_manage",
        "lark_full",
        "feishu_doc",
        "device_link",
        "device_transfer",
        "transfer",
        "wiki_propose_or_write",
        "search_trace",
    }
)

BTW_SYSTEM_PROMPT = (
    "你是 Nika 的 `/btw` 只读旁路快问助手。用户可能在主任务并发运行时"
    "顺手提问；你看到的背景快照可能略滞后。请直接、简明地回答问题，"
    "必要时用只读工具（read / grep / 只读 bash / wiki 检索）查看代码。"
    "严禁修改任何文件、仓库或外部状态，严禁创建计划、调度或召唤其他分身。"
)

BTW_USAGE_TEXT = "用法: /btw <问题>（只读旁路快问，不打断当前主任务）"

_BTW_RE = re.compile(r"^\s*/btw(?:\s+([\s\S]*))?$", re.IGNORECASE)
_ATTACHMENTS_BLOCK_RE = re.compile(
    r"^\[Attachments\][^\n]*\n(?:- [^\n]*(?:\n|$))*", re.MULTILINE
)
_ATTACHMENT_PATH_RE = re.compile(
    r", path=[^)\n]+\)", re.MULTILINE
)
_BTW_DENY_MSG = "/btw 为只读旁路模式，禁止编排、调度或写操作"

_BTW_SESSIONS: set[str] = set()


def is_btw_prompt(raw: str) -> bool:
    return bool(_BTW_RE.match(raw))


def extract_btw_body(raw: str) -> str:
    match = _BTW_RE.match(raw)
    return (match.group(1) or "").strip() if match else raw.strip()


def is_btw_session(session_id: str) -> bool:
    return session_id in _BTW_SESSIONS or session_id.startswith("btw_")


def make_btw_guard(runtime: NikaToolRuntime) -> PreToolHook:
    """Resident fail-closed guard keyed solely on the `/btw` session id."""

    async def _guard(
        tool_name: str,
        arguments: Mapping[str, Any],
        session_id: str,
        specialist: str,
    ) -> tuple[bool, str]:
        del specialist
        if not is_btw_session(session_id):
            return True, ""
        if runtime.get_identity(session_id) is None:
            return False, _BTW_DENY_MSG
        if (
            tool_name in BTW_FORBIDDEN_TOOLS
            or tool_name not in BTW_ALLOWED_TOOLS
        ):
            return False, _BTW_DENY_MSG
        if tool_name == "bash":
            return await check_readonly_bash(runtime, arguments, session_id)
        if tool_name == "read_tool_result":
            return True, ""
        spec = next(
            (s for s in runtime.catalog() if s.name == tool_name), None
        )
        if spec is None:
            return False, _BTW_DENY_MSG
        call = NextToolCall(
            call_id="btw_guard",
            name=tool_name,
            arguments=json.dumps(dict(arguments), ensure_ascii=False),
            operation_id="btw_guard",
        )
        refined = runtime.refine_calls(
            (ValidatedCall(call=call, spec=spec, arguments=arguments),)
        )[0]
        if refined.spec.effect != ToolEffect.READ_ONLY:
            return False, _BTW_DENY_MSG
        return True, ""

    return _guard


def register_btw_guard(runtime: NikaToolRuntime) -> None:
    """Install the resident `/btw` guard once per shared tool runtime."""
    if getattr(runtime, "_btw_guard_registered", False):
        return
    runtime._btw_guard_registered = True
    runtime.add_guard_hook(make_btw_guard(runtime))


def _refined_readonly(
    runtime: NikaToolRuntime, name: str, arguments: Mapping[str, Any]
) -> bool:
    if name == "bash":
        device = str(arguments.get("device") or "").strip()
        if (device and device != "local") or arguments.get("detach"):
            return False
        return classify_plan_bash(str(arguments.get("command") or ""))[0]
    if name == "read_tool_result":
        return True
    spec = next((s for s in runtime.catalog() if s.name == name), None)
    if spec is None:
        return False
    call = NextToolCall(
        call_id="btw_view",
        name=name,
        arguments=json.dumps(dict(arguments), ensure_ascii=False),
        operation_id="btw_view",
    )
    refined = runtime.refine_calls(
        (ValidatedCall(call=call, spec=spec, arguments=arguments),)
    )[0]
    return refined.spec.effect == ToolEffect.READ_ONLY


def _parse_call_args(call: ToolCall) -> Mapping[str, Any]:
    try:
        parsed = json.loads(call.arguments or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class BtwToolView:
    """Positive-whitelist + dynamic refiner view over the outermost runtime."""

    def __init__(self, inner: ToolRuntime, runtime: NikaToolRuntime) -> None:
        self._inner = inner
        self._runtime = runtime

    def _allowed(self, name: str, args: Mapping[str, Any]) -> bool:
        return (
            name in BTW_ALLOWED_TOOLS
            and name not in BTW_FORBIDDEN_TOOLS
            and _refined_readonly(self._runtime, name, args)
        )

    def catalog(self) -> Sequence[ToolSpec]:
        specs: list[ToolSpec] = []
        for spec in self._inner.catalog():
            if spec.name not in BTW_ALLOWED_TOOLS:
                continue
            if spec.name in BTW_FORBIDDEN_TOOLS:
                continue
            if spec.name == "wiki":
                params = dict(spec.parameters)
                props = dict(params.get("properties") or {})
                action = dict(props.get("action") or {})
                if "enum" in action:
                    action["enum"] = [
                        a for a in action["enum"] if a == "search"
                    ]
                    props["action"] = action
                    params["properties"] = props
                    spec = replace(spec, parameters=params)
            elif spec.name == "bash":
                params = dict(spec.parameters)
                props = dict(params.get("properties") or {})
                for hidden in ("device", "detach"):
                    props.pop(hidden, None)
                params["properties"] = props
                spec = replace(spec, parameters=params)
            specs.append(spec)
        return tuple(specs)

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        allowed = [
            c for c in calls if self._allowed(c.name, _parse_call_args(c))
        ]
        valid, issues = self._inner.validate(allowed)
        denied = tuple(
            ValidationIssue(
                call_id=c.call_id,
                name=c.name,
                message=_BTW_DENY_MSG,
            )
            for c in calls
            if not self._allowed(c.name, _parse_call_args(c))
        )
        return valid, (*issues, *denied)

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> ToolOutcome:
        if not self._allowed(call.name, arguments):
            return Completed(_BTW_DENY_MSG, is_error=True)
        return await self._inner.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )

    async def start(self) -> None:
        start_fn = getattr(self._inner, "start", None)
        if callable(start_fn):
            await start_fn()

    async def close(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            await close_fn()


def _clip_utf8_tail(text: str, max_chars: int, max_bytes: int) -> str:
    """Keep tail-priority slice within char and UTF-8 byte budgets."""
    raw = text.encode("utf-8")
    if len(text) <= max_chars and len(raw) <= max_bytes:
        return text
    chars = 0
    total = 0
    idx = len(text)
    while idx > 0:
        step_bytes = len(text[idx - 1].encode("utf-8"))
        if chars + 1 > max_chars or total + step_bytes > max_bytes:
            break
        chars += 1
        total += step_bytes
        idx -= 1
    return text[idx:]


def render_btw_snapshot(
    events: Sequence[Event],
    *,
    max_chars: int = BTW_CONTEXT_MAX_CHARS,
    max_bytes: int = BTW_CONTEXT_MAX_BYTES,
) -> str:
    """Render, strip local attachment paths, redact secrets, then bound."""
    raw = render_context_snapshot(events, max_chars=max_chars * 3)
    if not raw:
        return ""
    cleaned = _ATTACHMENTS_BLOCK_RE.sub("", raw)
    cleaned = _ATTACHMENT_PATH_RE.sub(")", cleaned)
    redacted = redact_secrets(cleaned).strip()
    if not redacted:
        return ""
    return _clip_utf8_tail(redacted, max_chars, max_bytes)


class BtwBusyError(RuntimeError):
    """Per-thread or global `/btw` concurrency limit reached (HTTP 429)."""


class BtwClosedError(RuntimeError):
    """Scheduler is shutting down."""


@dataclass
class _QueueDelivery:
    queue: asyncio.Queue[dict[str, Any] | None]
    delivered: bool = False

    async def deliver(self, message: FinalMessage) -> None:
        self.delivered = True
        self.queue.put_nowait(
            {
                "event": "btw_done",
                "content": redact_secrets(message.content or ""),
            }
        )


@dataclass
class _QueuePreview:
    queue: asyncio.Queue[dict[str, Any] | None]

    def publish(self, event: PreviewEvent) -> None:
        if event.kind != PreviewKind.DELTA:
            return
        if str(event.delta.get("channel", "content")) != "content":
            return
        delta = str(event.delta.get("delta", ""))
        if delta:
            self.queue.put_nowait({"event": "text_delta", "delta": delta})


@dataclass
class BtwHandle:
    btw_id: str
    session_id: str
    thread_key: str
    question: str
    events: asyncio.Queue[dict[str, Any] | None] = field(
        default_factory=asyncio.Queue
    )
    task: asyncio.Task[None] | None = None

    def cancel(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()


class BtwRunner:
    """Concurrency-bounded ephemeral `/btw` runner (zero SQLite writes)."""

    def __init__(
        self,
        *,
        store: Any,
        ledger: NikaLedger,
        runtime: NikaToolRuntime,
        provider_resolver: Callable[[str], ModelProvider],
    ) -> None:
        register_btw_guard(runtime)
        self._store = store
        self._ledger = ledger
        self._runtime = runtime
        self._provider_resolver = provider_resolver
        self._sem = asyncio.Semaphore(BTW_MAX_GLOBAL)
        self._by_thread: dict[str, set[str]] = {}
        self._handles: dict[str, BtwHandle] = {}
        self._closed = False

    @property
    def active_handles(self) -> tuple[BtwHandle, ...]:
        return tuple(self._handles.values())

    async def start(self, *, thread_key: str, question: str) -> BtwHandle:
        text = question.strip()
        if not text:
            raise ValueError("empty_btw_question")
        if len(text) > BTW_MAX_QUESTION_CHARS:
            raise ValueError("btw_question_too_long")
        if self._closed:
            raise BtwClosedError("scheduler_closed")
        active = self._by_thread.get(thread_key, set())
        if len(active) >= BTW_MAX_PER_THREAD or len(self._handles) >= (
            BTW_MAX_GLOBAL
        ):
            raise BtwBusyError("btw_concurrency_limit")
        await self._sem.acquire()
        try:
            if self._closed:
                raise BtwClosedError("scheduler_closed")
            btw_id = new_id("btw")
            session_id = f"btw_{new_id('sess')}"
            handle = BtwHandle(
                btw_id=btw_id,
                session_id=session_id,
                thread_key=thread_key,
                question=text,
            )
            self._handles[btw_id] = handle
            self._by_thread.setdefault(thread_key, set()).add(btw_id)
            _BTW_SESSIONS.add(session_id)
            handle.task = asyncio.create_task(self._run(handle))
            return handle
        except BaseException:
            self._sem.release()
            raise

    async def run_once(self, *, thread_key: str, question: str) -> str:
        """Collect a full answer (Feishu async side-channel card)."""
        handle = await self.start(thread_key=thread_key, question=question)
        answer = ""
        error = ""
        while True:
            item = await handle.events.get()
            if item is None:
                break
            kind = item.get("event")
            if kind == "btw_done":
                answer = str(item.get("content") or "")
            elif kind == "btw_error":
                error = str(item.get("error") or "旁路快问失败")
        if error and not answer:
            raise RuntimeError(error)
        return answer

    def stop_thread(self, thread_key: str) -> None:
        for hid in tuple(self._by_thread.get(thread_key, ())):
            handle = self._handles.get(hid)
            if handle is not None:
                handle.cancel()

    async def close(self) -> None:
        self._closed = True
        handles = tuple(self._handles.values())
        for handle in handles:
            handle.cancel()
        tasks = [h.task for h in handles if h.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _snapshot(self, thread_key: str, session_id: str) -> str:
        source = await self._ledger.get_latest_non_wish_card_task(thread_key)
        if source is None or not source.session_id:
            return ""
        if source.session_id == session_id:
            return ""
        surface = await self._store.load_surface(source.session_id)
        return render_btw_snapshot(surface)

    def _build_tools_and_config(
        self,
        handle: BtwHandle,
        mem_store: InMemoryEventStore,
        provider: ModelProvider | None = None,
    ) -> tuple[BtwToolView, LoopConfig]:
        if provider is None:
            provider = self._provider_resolver("main")
        window = 128_000
        describe = getattr(provider, "describe_models", None)
        if callable(describe):
            info = describe()
            raw = info.get("context_window") if isinstance(info, Mapping) else 0
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                window = raw
        loop_cfg = LoopConfig(
            system_prompt=BTW_SYSTEM_PROMPT,
            context_window=window,
            output_reserve=min(4096, max(0, window // 4)),
            max_steps=8,
            max_model_calls=10,
            max_tool_calls=16,
            turn_deadline_seconds=120.0,
        )
        identity = SessionIdentity(
            session_id=handle.session_id,
            task_id=handle.btw_id,
            specialist="btw",
            kind=TaskKind.INGRESS,
            depth=1,
        )
        scoped = self._runtime.scope(identity, BTW_ALLOWED_TOOLS)
        wrapped = with_result_reads(
            scoped, mem_store, loop_cfg.tool_result_bytes
        )
        outer = self._runtime.wrap_outermost(wrapped, identity)
        return BtwToolView(outer, self._runtime), loop_cfg

    async def _run(self, handle: BtwHandle) -> None:
        lineage_token = USAGE_LINEAGE.set(
            (handle.thread_key, handle.btw_id, "")
        )
        context_token = USAGE_CONTEXT.set(
            {"session_id": handle.session_id, "purpose": "btw"}
        )
        mem_store = InMemoryEventStore()
        delivery = _QueueDelivery(handle.events)
        try:
            snapshot = await self._snapshot(
                handle.thread_key, handle.session_id
            )
            initial_input = (
                f"[主会话近期背景快照（只读，可能滞后）]\n{snapshot}\n\n"
                f"[旁路问题]\n{handle.question}"
                if snapshot
                else handle.question
            )
            provider = self._provider_resolver("main")
            tools, loop_cfg = self._build_tools_and_config(
                handle, mem_store, provider
            )
            ctx = TurnContext(
                session_id=handle.session_id,
                initial_input=initial_input,
                config=loop_cfg,
                store=mem_store,
                provider=provider,
                tools=tools,
                delivery=delivery,
                input_id=handle.btw_id,
                preview=_QueuePreview(handle.events),
            )
            handle.events.put_nowait(
                {
                    "event": "btw_start",
                    "btw_id": handle.btw_id,
                    "session_id": handle.session_id,
                }
            )
            await tools.start()
            outcome = await AgentLoop().run(ctx)
            if not delivery.delivered:
                if outcome.status == TurnStatus.SUCCEEDED and outcome.content:
                    await delivery.deliver(
                        FinalMessage(
                            final_message_id=new_id("btw_msg"),
                            session_id=handle.session_id,
                            turn=outcome.turn,
                            step=outcome.step,
                            content=outcome.content,
                        )
                    )
                else:
                    detail = outcome.error or outcome.reason or "旁路快问未完成"
                    handle.events.put_nowait(
                        {
                            "event": "btw_error",
                            "error": redact_display_text(str(detail))[:400],
                        }
                    )
        except asyncio.CancelledError:
            handle.events.put_nowait(
                {"event": "btw_error", "error": "已停止", "cancelled": True}
            )
            raise
        except Exception as exc:
            logger.exception("Btw run %s crashed", handle.btw_id)
            handle.events.put_nowait(
                {
                    "event": "btw_error",
                    "error": redact_display_text(
                        f"{type(exc).__name__}: {exc}"
                    )[:400],
                }
            )
        finally:
            USAGE_CONTEXT.reset(context_token)
            USAGE_LINEAGE.reset(lineage_token)
            _BTW_SESSIONS.discard(handle.session_id)
            self._runtime.cleanup_session(handle.session_id)
            self._runtime.release_session_state(handle.session_id)
            self._handles.pop(handle.btw_id, None)
            ids = self._by_thread.get(handle.thread_key)
            if ids is not None:
                ids.discard(handle.btw_id)
                if not ids:
                    self._by_thread.pop(handle.thread_key, None)
            self._sem.release()
            handle.events.put_nowait(None)
