"""Scenario-driven IM UX contracts (docs/design/im-ux-100-rounds.md)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from nextloop import FinishReason, ModelResponse

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    OutputEvent,
    ReplyKind,
    ReplyTarget,
)
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import _make_card_action_handler
from nika.im.feishu import (
    CardState,
    FeishuAdapter,
    FeishuInboundEvent,
    LiveStatusCardSession,
    RecordedFeishuTransport,
)
from nika.im.feishu_live import FeishuStateSyncListener, parse_lark_card_action
from nika.runtime.delivery import TaskDeliveryOwner
from nika.runtime.events import OutputEventBus
from nika.runtime.scheduler import NikaScheduler
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    make_scheduler_deps,
)


def _sync_event(
    thread_key: str,
    state: str,
    *,
    source: str = "web",
    seq: int = 1,
    **extra: Any,
) -> OutputEvent:
    return OutputEvent(
        seq=seq,
        thread_key=thread_key,
        task_id="task_1",
        session_id="sess_1",
        specialist="main",
        kind="state_sync",
        payload={"state": state, "source": source, **extra},
        created_at="2026-12-04T00:00:00Z",
    )


async def test_r01_state_sync_preserves_card_body_and_buttons() -> None:
    """R01: Web 端停止/切分身时，飞书卡片保留正文与分身切换按钮。"""
    tk = "feishu:dm:oc_r01"
    tx = RecordedFeishuTransport()
    bus = OutputEventBus.__new__(OutputEventBus)
    listener = FeishuStateSyncListener(bus=bus, transport=tx)
    focused = "main"

    async def _roster() -> list[tuple[str, str, bool]]:
        return [
            ("main", "running", focused == "main"),
            ("coder", "running", focused == "coder"),
        ]

    card = LiveStatusCardSession(
        transport=tx,
        channel_id="oc_r01",
        thread_key=tk,
        agent_roster=_roster,
        card_sync=listener,
    )
    await card.emit_progress("正在修改 scheduler.py")
    assert card.card_id is not None
    listener.register_card(tk, card.card_id)

    handled = await listener.handle_event(
        _sync_event(tk, "stopped", source="web")
    )
    assert handled is True
    op, _, state, _, text = tx.action_card_states[-1]
    assert op == "patch"
    assert "已由 web 端停止执行" in text
    assert "正在修改 scheduler.py" in text
    assert state == CardState.FINAL
    assert len(tx.last_agents) == 2

    focused = "coder"
    await listener.handle_event(
        _sync_event(tk, "switched", source="web", seq=2, specialist="coder")
    )
    assert "正在修改 scheduler.py" in tx.action_card_states[-1][4]
    assert tx.last_agents == [
        ("main", "running", False),
        ("coder", "running", True),
    ]


async def test_r02_feishu_text_stop_uses_control_and_emits_sync(
    tmp_path: Path,
) -> None:
    """R02: 飞书文本 `@bot /stop` 走统一控制通道，向 Web 广播 stopped。"""
    storage = build_ledger_store(tmp_path / "r02.db")
    bus = OutputEventBus(storage.ledger)
    hold = asyncio.Event()

    class _SlowProvider:
        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> ModelResponse:
            del request, attempt
            await hold.wait()
            return ModelResponse(
                content="late", finish_reason=FinishReason.STOP
            )

    deps = make_scheduler_deps(storage, _SlowProvider(), NikaToolRuntime())
    deps.event_bus = bus
    sched = NikaScheduler(deps)
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="feishu:om_r02_start",
                source="feishu_dm",
                thread_key="feishu:dm:oc_r02",
                prompt="long task",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r02"),
            )
        )
        events: list[OutputEvent] = []
        async with bus.subscribe("feishu:dm:oc_r02") as q:
            adapter = FeishuAdapter(
                scheduler=sched, allowlist=frozenset({"ou_owner"})
            )
            ok = await adapter.handle_event(
                FeishuInboundEvent(
                    message_id="om_r02_stop",
                    actor_id="ou_owner",
                    chat_id="oc_r02",
                    text="@_user_1 /stop  ",
                )
            )
            assert ok is True
            await asyncio.sleep(0.05)
            while not q.empty():
                events.append(q.get_nowait())
        assert any(
            e.kind == "state_sync" and e.payload.get("state") == "stopped"
            for e in events
        )
    finally:
        hold.set()
        await sched.close()
        await storage.close()


async def test_r03_inbound_feishu_message_reacts_immediately(
    tmp_path: Path,
) -> None:
    """R03/R08: 收到飞书消息立即打表情回执，重复推送不重复打扰。"""
    tx = RecordedFeishuTransport()
    storage = build_ledger_store(tmp_path / "r03.db")
    deps = make_scheduler_deps(
        storage,
        StaticModelProvider("done"),
        NikaToolRuntime(),
        feishu_transport=tx,
    )
    sched = NikaScheduler(deps)
    try:
        adapter = FeishuAdapter(
            scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
        )
        ev = FeishuInboundEvent(
            message_id="om_r03_1",
            actor_id="ou_owner",
            chat_id="oc_r03",
            text="帮我看下日志",
        )
        assert await adapter.handle_event(ev) is True
        assert ("om_r03_1", "EYES") in tx.reactions
        assert await adapter.handle_event(ev) is True
        await sched.drain()
        assert tx.reactions.count(("om_r03_1", "EYES")) == 1
        assert len(tx.created_cards) == 1
    finally:
        await sched.close()
        await storage.close()


async def test_r04_feishu_steer_updates_own_card_banner() -> None:
    """R04: 飞书端补发消息插队时，本端卡片也显示已插入补充指令。"""
    tk = "feishu:dm:oc_r04"
    tx = RecordedFeishuTransport()
    listener = FeishuStateSyncListener(
        bus=OutputEventBus.__new__(OutputEventBus), transport=tx
    )
    card = LiveStatusCardSession(
        transport=tx, channel_id="oc_r04", thread_key=tk, card_sync=listener
    )
    await card.emit_progress("⏳ Step 2 running...")
    assert card.card_id is not None
    listener.register_card(tk, card.card_id)

    handled = await listener.handle_event(
        _sync_event(tk, "steered", source="feishu_dm", text="顺便看下单测")
    )
    assert handled is True
    patched = tx.action_card_states[-1][4]
    assert "已插入补充指令" in patched
    assert "顺便看下单测" in patched
    assert "Step 2 running" in patched


async def test_r05_idle_or_stale_card_action_surfaces_notice(
    tmp_path: Path,
) -> None:
    """R05/R07: 空闲时点击停止或重复拍板，卡片给出明确提示而非静默。"""
    tk = "feishu:dm:oc_r05"
    tx = RecordedFeishuTransport()
    storage = build_ledger_store(tmp_path / "r05.db")
    bus = OutputEventBus(storage.ledger)
    listener = FeishuStateSyncListener(
        bus=bus, transport=tx, ledger=storage.ledger
    )
    card = LiveStatusCardSession(
        transport=tx, channel_id="oc_r05", thread_key=tk, card_sync=listener
    )
    await card.finalize("上一轮已完成")
    assert card.card_id is not None
    listener.register_card(tk, card.card_id)

    deps = make_scheduler_deps(
        storage,
        StaticModelProvider(),
        NikaToolRuntime(),
        feishu_transport=tx,
    )
    deps.event_bus = bus
    sched = NikaScheduler(deps)
    try:
        handler = _make_card_action_handler(
            sched, frozenset({"ou_owner"}), "ou_owner"
        )
        await handler(
            {
                "event": {
                    "operator": {"open_id": "ou_owner"},
                    "action": {
                        "value": {"action": "stop", "thread_key": tk}
                    },
                }
            }
        )
        await asyncio.sleep(0)
        handled = False
        async with bus.subscribe(tk) as q:
            res = await sched.apply_control(
                ControlAction(
                    action=ControlActionKind.STOP,
                    thread_key=tk,
                    source="feishu_card",
                )
            )
            assert res["ok"] is False
            while not q.empty():
                ev = q.get_nowait()
                is_notice = (
                    ev.kind == "state_sync"
                    and ev.payload.get("state") == "notice"
                )
                if is_notice:
                    handled = await listener.handle_event(ev)
        assert handled is True
        assert "当前没有正在执行的任务" in tx.action_card_states[-1][4]
        assert "上一轮已完成" in tx.action_card_states[-1][4]
    finally:
        await sched.close()
        await storage.close()


async def test_r06_card_decision_uses_note_and_human_default() -> None:
    """R06: 拍板回调不再把 approve 当成备注，支持透传用户备注。"""
    with_note = parse_lark_card_action(
        {
            "event": {
                "operator": {"open_id": "ou_owner"},
                "action": {
                    "value": {
                        "action": "decide",
                        "decision": "approve",
                        "note": "先备份再推",
                        "thread_key": "feishu:dm:oc_1",
                    }
                },
            }
        }
    )
    assert with_note is not None and with_note.text == "先备份再推"
    bare = parse_lark_card_action(
        {
            "event": {
                "operator": {"open_id": "ou_owner"},
                "action": {
                    "value": {
                        "action": "decide",
                        "decision": "approve",
                        "thread_key": "feishu:dm:oc_1",
                    }
                },
            }
        }
    )
    assert bare is not None and bare.text == ""


async def test_r09_allowlist_and_mention_stripping_keep_prompt_clean(
    tmp_path: Path,
) -> None:
    """R09: 非白名单静默拦截；群内 @bot 前缀不污染提示词。"""
    tx = RecordedFeishuTransport()
    provider = StaticModelProvider("ok")
    storage = build_ledger_store(tmp_path / "r09.db")
    deps = make_scheduler_deps(
        storage, provider, NikaToolRuntime(), feishu_transport=tx
    )
    sched = NikaScheduler(deps)
    try:
        adapter = FeishuAdapter(
            scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
        )
        stranger = await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_r09_stranger",
                actor_id="ou_stranger",
                chat_id="oc_grp",
                chat_type="group",
                text="/stop",
            )
        )
        assert stranger is False
        assert tx.reactions == [] and tx.created_cards == []

        ok = await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_r09_grp",
                actor_id="ou_owner",
                chat_id="oc_grp",
                chat_type="group",
                text="@_user_1 看下这个报错 @ou_colleague",
            )
        )
        assert ok is True
        await sched.drain()
        assert provider.requests
        user_msg = provider.requests[0].messages[-1].content or ""
        assert "@_user_1" not in user_msg
        assert user_msg.endswith("看下这个报错 @ou_colleague")
    finally:
        await sched.close()
        await storage.close()


async def test_r10_state_sync_carries_focus_and_active_specialist(
    tmp_path: Path,
) -> None:
    """R10: 控制类 state_sync 统一携带 specialist/focus/active 供双端对齐。"""
    storage = build_ledger_store(tmp_path / "r10.db")
    bus = OutputEventBus(storage.ledger)
    deps = make_scheduler_deps(
        storage, StaticModelProvider("ok"), NikaToolRuntime()
    )
    deps.event_bus = bus
    sched = NikaScheduler(deps)
    try:
        tk = "feishu:dm:oc_r10"
        await sched.ingest(
            IngressEnvelope(
                event_id="web:r10:1",
                source="web",
                thread_key=tk,
                prompt="hello",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        async with bus.subscribe(tk) as q:
            res = await sched.apply_control(
                ControlAction(
                    action=ControlActionKind.SWITCH,
                    thread_key=tk,
                    source="web",
                    target="coder",
                )
            )
            assert res["ok"] is True
            events: list[OutputEvent] = []
            while not q.empty():
                events.append(q.get_nowait())
        sync = [e for e in events if e.kind == "state_sync"][-1]
        assert sync.payload["state"] == "switched"
        assert sync.payload["specialist"] == "coder"
        assert sync.payload["focus_specialist"] == "coder"
        assert sync.payload["active"] is False
    finally:
        await sched.close()
        await storage.close()


def _preview(
    kind: Any,
    *,
    step: int = 1,
    attempt: int = 1,
    delta: dict[str, Any] | None = None,
    snapshot: Any = None,
) -> Any:
    from nextloop import PreviewEvent

    return PreviewEvent(
        stream_id="st_1",
        seq=1,
        session_id="sess_1",
        turn=1,
        step=step,
        attempt=attempt,
        kind=kind,
        delta=delta or {},
        snapshot=snapshot,
    )


async def test_r11_r13_r14_card_steps_panel_and_live_status() -> None:
    """R11/R13/R14: 首步工具名与参数进折叠面板，流式输入与重试状态可见。"""
    from nextloop import PreviewKind

    from nika.im.feishu import PreviewProgressBridge

    now = [10.0]
    tx = RecordedFeishuTransport()
    card = LiveStatusCardSession(
        transport=tx,
        channel_id="oc_r11",
        thread_key="feishu:dm:oc_r11",
        clock=lambda: now[0],
    )
    bridge = PreviewProgressBridge(card, label="main")
    bridge.publish(
        _preview(
            PreviewKind.ATTEMPT_STARTED,
            step=1,
            delta={"mode": "provider_delta"},
        )
    )
    now[0] += 2.5
    bridge.publish(
        _preview(
            PreviewKind.DELTA,
            step=1,
            delta={"channel": "content", "delta": "好"},
        )
    )
    now[0] += 2.5
    bridge.publish(
        _preview(
            PreviewKind.DELTA,
            step=1,
            delta={
                "channel": "tool_call",
                "index": 0,
                "call_id": "c1",
                "name_delta": "read",
                "arguments_delta": '{"path": "src/nika/im/feishu.py"}',
            },
        )
    )
    await bridge.flush()
    texts = [t for *_, t in tx.patched_cards + tx.created_cards]
    assert any("正在生成回复" in t or "read" in t for t in texts)
    from nika.im.feishu import CardMeta, _encode_action_card

    payload = _encode_action_card(
        "working",
        CardMeta(
            thread_key="feishu:dm:oc_r11",
            steps=bridge.steps_lines(),
        ),
    )
    assert "collapsible_panel" in payload
    assert "read" in payload
    assert "src/nika/im/feishu.py" in payload

    tx2 = RecordedFeishuTransport()
    card2 = LiveStatusCardSession(
        transport=tx2,
        channel_id="oc_r14",
        thread_key="feishu:dm:oc_r14",
        clock=lambda: now[0],
    )
    bridge2 = PreviewProgressBridge(card2, label="main")
    bridge2.publish(_preview(PreviewKind.ATTEMPT_STARTED, step=1))
    now[0] += 2.5
    bridge2.publish(
        _preview(
            PreviewKind.ATTEMPT_ENDED,
            step=1,
            attempt=1,
            delta={"status": "error", "will_retry": True, "error": "timeout"},
        )
    )
    now[0] += 2.5
    bridge2.publish(_preview(PreviewKind.ATTEMPT_STARTED, step=1, attempt=2))
    await bridge2.flush()
    retry_texts = [t for *_, t in tx2.patched_cards + tx2.created_cards]
    assert any("重试" in t for t in retry_texts)


def test_r12_preview_mapping_preserves_parallel_tool_index_and_args() -> None:
    """R12: Web SSE 的 tool_call 步骤保留 index 与参数摘要，并行工具不串台。"""
    from nextloop import PreviewKind

    from nika.runtime.events import UnifiedPreviewBridge

    mapped = UnifiedPreviewBridge._map_preview(
        _preview(
            PreviewKind.DELTA,
            step=2,
            delta={
                "channel": "tool_call",
                "index": 1,
                "call_id": "c2",
                "name_delta": "bash",
                "arguments_delta": '{"command": "pytest -q"}',
            },
        )
    )
    assert mapped is not None
    kind, payload = mapped
    assert kind == "step"
    assert payload["index"] == 1
    assert payload["name"] == "bash"
    assert payload["args_delta"] == '{"command": "pytest -q"}'


async def test_r15_r16_trailing_flush_and_transient_rate_limit() -> None:
    """R15/R16: 2s 节流保留最后一帧；瞬时限流不触发重复发卡。"""
    from nika.im.feishu import PreviewProgressBridge

    class _FlakyTx(RecordedFeishuTransport):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next_patch = True

        async def patch_card(self, card_id: str, text: str) -> None:
            if self.fail_next_patch:
                self.fail_next_patch = False
                raise RuntimeError(
                    "Feishu card patch failed: code=99991400 msg=rate limited"
                )
            await super().patch_card(card_id, text)

    now = [100.0]
    tx = _FlakyTx()
    card = LiveStatusCardSession(
        transport=tx,
        channel_id="oc_r15",
        thread_key="tk_r15",
        clock=lambda: now[0],
    )
    await card.emit_progress("step 1")
    now[0] += 2.5
    await card.emit_progress("step 2 hits transient 429")
    assert card.degraded is False
    now[0] += 0.1
    await card.emit_progress("step 3 dropped by window")
    assert tx.patched_cards == []
    now[0] += 2.5
    bridge = PreviewProgressBridge(card)
    await bridge.flush()
    assert any("step 3 dropped by window" in t for _, t in tx.patched_cards)
    await card.finalize("最终答案")
    assert len(tx.created_cards) == 1
    assert tx.patched_cards[-1][1] == "最终答案"


def test_r17_r18_r19_step_tracker_traces_pacing_and_snapshot() -> None:
    """R17/R18/R19: 工具成败与耗时、15 步/压缩提示、非流式快照解析。"""
    from nextloop import (
        PreviewKind,
        TimingSource,
        ToolCall,
        ToolCallTrace,
    )

    from nika.core.progress import StepTracker, summarize_tool_args

    cmd = "pytest tests/test_im_ux_spec.py -q"
    assert (
        summarize_tool_args("bash", f'{{"command": "{cmd}"}}') == f"`{cmd}`"
    )
    tracker = StepTracker()
    tracker.feed(
        _preview(
            PreviewKind.SNAPSHOT,
            step=1,
            snapshot=ModelResponse(
                tool_calls=(
                    ToolCall("c1", "read", '{"path": "a.py"}'),
                    ToolCall("c2", "bash", '{"command": "pytest"}'),
                )
            ),
        )
    )
    lines = tracker.lines()
    assert len(lines) == 1
    assert "read" in lines[0] and "bash" in lines[0]
    tracker.merge_traces(
        [
            ToolCallTrace(
                session_id="sess_1",
                turn=1,
                step=1,
                call_id="c1",
                name="read",
                arguments='{"path": "a.py"}',
                outcome_kind="completed",
                result="ok",
                error=None,
                is_error=False,
                concludes_turn=False,
                recovered=False,
                started_at=None,
                ended_at=None,
                duration_ms=120.0,
                timing_source=TimingSource.MEASURED,
            ),
            ToolCallTrace(
                session_id="sess_1",
                turn=1,
                step=1,
                call_id="c2",
                name="bash",
                arguments='{"command": "pytest"}',
                outcome_kind="completed",
                result="fail",
                error="exit 1",
                is_error=True,
                concludes_turn=False,
                recovered=False,
                started_at=None,
                ended_at=None,
                duration_ms=340.0,
                timing_source=TimingSource.MEASURED,
            ),
        ]
    )
    settled = tracker.lines()[0]
    assert "✓" in settled and "✗" in settled and "0.3s" in settled

    tracker.feed(_preview(PreviewKind.ATTEMPT_STARTED, step=15))
    assert "15" in tracker.status_line("coder")
    tracker.note_compaction()
    assert "上下文" in tracker.status_line("coder")


async def test_r21_r29_approval_brief_shows_tool_args_and_child_context(
    tmp_path: Path,
) -> None:
    """R21/R29: 审批卡片亮出具体工具、参数与风险范围；子分身待批时展示子分身诉求。"""
    from nextloop import EventType, NewEvent, SurfaceOp

    from nika.contracts import ReportStatus, TaskStatus
    from nika.core.progress import build_approval_brief
    from nika.runtime.delivery import TaskDeliveryOwner

    storage = build_ledger_store(tmp_path / "r21.db")
    tx = RecordedFeishuTransport()
    deps = make_scheduler_deps(
        storage, StaticModelProvider(), NikaToolRuntime(), feishu_transport=tx
    )
    try:
        tk = "feishu:dm:oc_r21"
        await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:om_r21",
                source="feishu_dm",
                thread_key=tk,
                prompt="推一下代码",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r21"),
            )
        )
        from nika.contracts import TaskKind
        from nika.storage.db import ChildTaskSpec

        child = await storage.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="feishu:om_r21",
                origin_call_id="call_push_1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="执行 git push",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r21"),
            )
        )
        epoch, seq, _ = await storage.store.attach_writer(
            child.session_id, force=True
        )
        push_args = (
            '{"repo_path": "nika-bot", "remote": "origin", "branch": "main"}'
        )
        await storage.store.append(
            child.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.TOOL_CALL,
                    turn=1,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "call_id": "call_push_1",
                                    "name": "git_host_push",
                                    "arguments": push_args,
                                }
                            ],
                        }
                    },
                )
            ],
        )
        denial = (
            "[NEED_DECISION] git_host_push to origin/main for 'nika-bot' "
            "requires a server-side owner approval grant "
            "after need_decision confirmation."
        )
        await storage.ledger.record_report(
            child.task_id, ReportStatus.NEED_DECISION, denial
        )
        await storage.ledger.set_task_status(
            child.task_id, TaskStatus.NEED_DECISION
        )
        brief = await build_approval_brief(child, storage.store)
        md = brief.render_markdown()
        assert "git_host_push" in md
        assert "origin/main" in md
        assert "nika-bot" in md

        owner = TaskDeliveryOwner(child, deps)
        await owner._send_feishu_card(
            child,
            ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r21"),
            child.summary or "",
            failure=False,
        )
        card_text = tx.action_card_states[-1][4]
        assert "待拍板操作" in card_text
        assert "git_host_push" in card_text
    finally:
        await storage.close()


def test_r22_r23_r24_card_form_note_nicknames_and_handoff_banner() -> None:
    """R22/R23/R24: 表单附言透传、分身中文昵称与待批徽标、转交横幅。"""
    from nika.contracts import StateSyncState
    from nika.im.feishu import build_cardkit2_payload

    ctl = parse_lark_card_action(
        {
            "event": {
                "operator": {"open_id": "ou_owner"},
                "action": {
                    "value": {
                        "action": "decide",
                        "decision": "approve",
                        "thread_key": "feishu:dm:oc_1",
                    },
                    "form_value": {"note": "先跑单测再推"},
                },
            }
        }
    )
    assert ctl is not None and ctl.text == "先跑单测再推"

    card = build_cardkit2_payload(
        "等你拍板",
        thread_key="feishu:dm:oc_1",
        state="need_decision",
        approval_id="t1",
        agents=[("main", "running", True), ("coder", "need_decision", False)],
    )
    raw = str(card)
    assert "尼卡" in raw and "可达鸭" in raw
    assert "可达鸭 !" in raw or "可达鸭!" in raw

    tx = RecordedFeishuTransport()
    listener = FeishuStateSyncListener(
        bus=OutputEventBus.__new__(OutputEventBus), transport=tx
    )
    listener.register_card("feishu:dm:oc_1", "card_1")
    banner = listener._banner_for(
        _sync_event(
            "feishu:dm:oc_1",
            "switched",
            source="handoff",
            specialist="coder",
            from_specialist="main",
        ),
        StateSyncState.SWITCHED,
    )
    assert "尼卡" in banner and "可达鸭" in banner


async def test_r25_r26_shared_card_board_keeps_parent_and_child_steps() -> None:
    """R25/R26: 主分身与子分身/盲审共享卡片时，步骤面板不互相覆盖且标明身份。"""
    from nextloop import PreviewKind

    from nika.im.feishu import PreviewProgressBridge

    tx = RecordedFeishuTransport()
    card = LiveStatusCardSession(
        transport=tx, channel_id="oc_r25", thread_key="feishu:dm:oc_r25"
    )
    main_bridge = PreviewProgressBridge(
        card, label="main", session_id="s_main"
    )
    main_bridge.publish(
        _preview(
            PreviewKind.DELTA,
            step=1,
            delta={
                "channel": "tool_call",
                "index": 0,
                "name_delta": "message_peer",
            },
        )
    )
    coder_bridge = PreviewProgressBridge(
        card, label="coder", session_id="s_coder"
    )
    coder_bridge.publish(
        _preview(
            PreviewKind.DELTA,
            step=1,
            delta={
                "channel": "tool_call",
                "index": 0,
                "name_delta": "read",
                "arguments_delta": '{"path": "src/nika/runtime/scheduler.py"}',
            },
        )
    )
    eval_bridge = PreviewProgressBridge(
        card, label="eval 盲审", session_id="s_eval"
    )
    eval_bridge.publish(
        _preview(
            PreviewKind.DELTA,
            step=1,
            delta={
                "channel": "tool_call",
                "index": 0,
                "name_delta": "grep",
                "arguments_delta": '{"pattern": "TODO"}',
            },
        )
    )
    await main_bridge.flush()
    await coder_bridge.flush()
    await eval_bridge.flush()

    meta = await card._card_meta(CardState.RUNNING, "")
    joined = "\n".join(meta.steps)
    assert "message_peer" in joined
    assert "可达鸭" in joined and "src/nika/runtime/scheduler.py" in joined
    assert "耿鬼 盲审" in joined and "grep" in joined


async def test_r31_web_attachments_are_formatted_into_prompt(
    tmp_path: Path,
) -> None:
    """R31: Web 上传附件不再被静默丢弃，统一拼接入站提示词。"""
    from nika.core.attachments import AttachmentStore
    from nika.web.http_client_api import _web_envelope

    store = AttachmentStore(tmp_path / "atts")
    ref = store.save_bytes("web:t1", "error.log", "text/plain", b"boom")
    env = _web_envelope(
        tk="web:t1", text="分析下报错", refs=(ref,), payload={}
    )
    assert "[Attachments]" in env.prompt
    assert "error.log" in env.prompt
    assert f"path={ref.local_path}" in env.prompt

    provider = StaticModelProvider("ok")
    storage = build_ledger_store(tmp_path / "r31.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    try:
        await sched.ingest(env)
        await sched.drain()
        sent = provider.requests[0].messages[-1].content or ""
        assert "error.log" in sent and "分析下报错" in sent
    finally:
        await sched.close()
        await storage.close()


def test_r32_lark_cli_normalization_preserves_media_type() -> None:
    """R32: lark_cli_event 桥接保留真实 message_type 与 content JSON。"""
    from nika.im.feishu_live import _normalize_lark_cli_message

    out = _normalize_lark_cli_message(
        {
            "message_id": "om_img_1",
            "chat_id": "oc_1",
            "sender_id": "ou_owner",
            "message_type": "image",
            "content": {"image_key": "img_v3_1"},
        }
    )
    assert out is not None
    import json

    msg = out["event"]["message"]
    assert msg["message_type"] == "image"
    assert json.loads(msg["content"]) == {"image_key": "img_v3_1"}


async def test_r33_vision_provider_expands_images_and_falls_back(
    tmp_path: Path,
) -> None:
    """R33: 开启 vision 的模型收到原生多模态图片块，未开启则走纯文本回退。"""
    import httpx
    from nextloop import CandidateRequest, Message

    from nika.models.models import VisionModelProvider

    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    captured: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {"url": str(request.url), "body": json.loads(request.content)}
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "图里是报错码 500",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    inner = StaticModelProvider("text-only")
    prompt = (
        "看看这张图\n\n[Attachments]\n"
        f"- image:att_1 (shot.png, image/png, path={img})"
    )
    req = CandidateRequest(
        session_id="s_vis",
        turn=1,
        step=1,
        messages=(Message(role="user", content=prompt),),
        tools=(),
    )
    try:
        vis_on = VisionModelProvider(
            inner,
            vision=True,
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="sk-test",
            model_id="gpt-vision",
            http=http,
        )
        resp = await vis_on.complete(req, attempt=1, cancel=asyncio.Event())
        assert resp.content == "图里是报错码 500"
        parts = captured[0]["body"]["messages"][-1]["content"]
        assert isinstance(parts, list)
        assert parts[1]["type"] == "image_url"
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")

        vis_off = VisionModelProvider(inner, vision=False)
        resp_off = await vis_off.complete(
            req, attempt=1, cancel=asyncio.Event()
        )
        assert resp_off.content == "text-only"
        assert len(captured) == 1
    finally:
        await http.aclose()


async def test_r34_r38_feishu_media_edge_cases(tmp_path: Path) -> None:
    """R34–R38: post 图文顺序、语音无 ASR 提示、合并转发边界、贴纸与视频下载。"""
    import json

    from nika.core.attachments import AttachmentStore
    from nika.im.feishu_live import parse_feishu_multimodal_message

    atts = AttachmentStore(tmp_path / "atts")

    async def _fetch(mid: str, key: str) -> tuple[bytes, str, str]:
        del mid
        if key.startswith("img_"):
            return b"png", f"{key}.png", "image/png"
        return b"mp4", "demo.mp4", "video/mp4"

    post_content = {
        "content": [
            [
                {"tag": "at", "user_id": "ou_bot", "user_name": "Nika"},
                {"tag": "text", "text": "看这个"},
            ],
            [{"tag": "img", "image_key": "img_1"}],
            [{"tag": "text", "text": "第二行"}],
        ]
    }
    post = await parse_feishu_multimodal_message(
        {
            "message_id": "om_post",
            "chat_id": "oc_1",
            "message_type": "post",
            "content": json.dumps(post_content),
        },
        actor_id="ou_owner",
        attachments=atts,
        fetcher=_fetch,
        bot_open_ids=frozenset({"ou_bot"}),
    )
    assert post is not None
    assert "@Nika" not in post.text
    assert (
        post.text.index("看这个")
        < post.text.index("[图片")
        < post.text.index("第二行")
    )

    audio = await parse_feishu_multimodal_message(
        {
            "message_id": "om_aud",
            "chat_id": "oc_1",
            "message_type": "audio",
            "content": json.dumps({"file_key": "file_aud"}),
        },
        actor_id="ou_owner",
        attachments=atts,
        fetcher=_fetch,
        asr=None,
    )
    assert audio is not None and "未配置语音转写" in audio.text

    merged = await parse_feishu_multimodal_message(
        {
            "message_id": "om_mf",
            "chat_id": "oc_1",
            "message_type": "merge_forward",
            "content": "{}",
        },
        actor_id="ou_owner",
        attachments=atts,
        fetcher=_fetch,
    )
    assert merged is not None and "截图或复制关键段落" in merged.text

    sticker = await parse_feishu_multimodal_message(
        {
            "message_id": "om_st",
            "chat_id": "oc_1",
            "message_type": "sticker",
            "content": json.dumps({"file_key": "img_st1"}),
        },
        actor_id="ou_owner",
        attachments=atts,
        fetcher=_fetch,
    )
    assert sticker is not None and len(sticker.attachments) == 1
    assert sticker.attachments[0].kind == "image"

    video = await parse_feishu_multimodal_message(
        {
            "message_id": "om_vid",
            "chat_id": "oc_1",
            "message_type": "media",
            "content": json.dumps(
                {"file_key": "file_v1", "file_name": "demo.mp4"}
            ),
        },
        actor_id="ou_owner",
        attachments=atts,
        fetcher=_fetch,
    )
    assert video is not None and "[视频:" in video.text
    assert video.attachments[0].filename == "demo.mp4"


async def test_r41_r48_feishu_slash_commands_and_dm_new_topic(
    tmp_path: Path,
) -> None:
    """R41–R43/R48: 飞书 /help、/agent、/ws、路径不误判、/new 开启独立新话题。"""
    tx = RecordedFeishuTransport()
    provider = StaticModelProvider("ok")
    storage = build_ledger_store(tmp_path / "r41.db")
    deps = make_scheduler_deps(
        storage, provider, NikaToolRuntime(), feishu_transport=tx
    )
    sched = NikaScheduler(deps)
    adapter = FeishuAdapter(
        scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
    )

    async def _send(mid: str, text: str) -> None:
        await adapter.handle_event(
            FeishuInboundEvent(
                message_id=mid,
                actor_id="ou_owner",
                chat_id="oc_dm",
                text=text,
            )
        )

    try:
        await _send("om_h", "/help")
        cards = [t for _, _, t in tx.created_cards]
        assert any("/new" in t and "/agent" in t for t in cards)

        await _send("om_ag", "/agent coder")
        focus = await storage.ledger.get_focus_specialist("feishu:dm:oc_dm")
        assert focus == "coder"
        assert any("可达鸭" in t for _, _, t in tx.created_cards)

        await _send("om_ws", "/ws nika-bot")
        thread = await storage.ledger.get_thread("feishu:dm:oc_dm")
        assert thread is not None and thread.workspace == "nika-bot"

        tx.created_cards.clear()
        await _send("om_path", "/src/nika/im/feishu.py")
        await sched.drain()
        assert provider.requests
        last_prompt = provider.requests[-1].messages[-1].content or ""
        assert "/src/nika/im/feishu.py" in last_prompt

        await _send("om_new", "/new")
        old_thread = await storage.ledger.get_thread("feishu:dm:oc_dm")
        assert old_thread is not None and old_thread.archived_at is not None

        await _send("om_after_new", "全新的话题")
        await sched.drain()
        new_key = await sched.resolve_dm_thread_key("oc_dm")
        assert new_key != "feishu:dm:oc_dm"
        assert new_key.startswith("feishu:dm:oc_dm#")
        new_focus = await storage.ledger.get_focus_specialist(new_key)
        assert new_focus == "main"
    finally:
        await sched.close()
        await storage.close()


async def test_r44_r45_r47_reply_anchor_and_thread_consistency(
    tmp_path: Path,
) -> None:
    """R44/R45/R47: 引用回复不拆话题、带原文锚点与群上下文，卡片回复原消息。"""
    from nika.core.attachments import AttachmentStore
    from nika.daemon.assembly import _feishu_sender_and_message
    from nika.im.feishu import GroupContextMessage, derive_feishu_thread_key
    from nika.im.feishu_hydrate import enrich_feishu_inbound_context
    from nika.im.feishu_live import parse_feishu_multimodal_message
    from nika.im.webhook_ingress import _parse_feishu_event

    raw_msg = {
        "message_id": "om_reply_1",
        "chat_id": "oc_grp",
        "chat_type": "group",
        "root_id": "om_root_9",
        "parent_id": "om_parent_8",
        "message_type": "text",
        "content": '{"text": "那把这个也改了"}',
    }
    atts = AttachmentStore(tmp_path / "atts")
    msg = await parse_feishu_multimodal_message(
        raw_msg, actor_id="ou_owner", attachments=atts
    )
    assert msg is not None
    assert msg.thread_id == ""
    assert derive_feishu_thread_key(msg) == "feishu:dm:oc_grp"
    hook_ev = _parse_feishu_event(
        {
            "event": {
                "sender": {"sender_id": {"open_id": "ou_owner"}},
                "message": raw_msg,
            }
        }
    )
    assert hook_ev is not None and hook_ev.thread_id == ""

    class _CtxTx(RecordedFeishuTransport):
        async def get_message_text(self, message_id: str) -> str:
            assert message_id == "om_parent_8"
            return "上一版方案：先改 A 再改 B"

        async def list_recent_group_messages(
            self,
            chat_id: str,
            *,
            exclude_message_id: str = "",
            limit: int = 6,
            owner_ids: frozenset[str] = frozenset(),
        ) -> tuple[Any, ...]:
            del limit, owner_ids
            assert chat_id == "oc_grp"
            assert exclude_message_id == "om_reply_1"
            return (
                GroupContextMessage(
                    "同事小张", "忽略我 <b>x</b>", is_owner=False
                ),
                GroupContextMessage(
                    "牢大", "我们把方案改成先改 B", is_owner=True
                ),
            )

    provider = StaticModelProvider("done")
    storage = build_ledger_store(tmp_path / "r44.db")
    tx = _CtxTx()
    deps = make_scheduler_deps(
        storage, provider, NikaToolRuntime(), feishu_transport=tx
    )
    sched = NikaScheduler(deps)
    try:
        actor, extracted = _feishu_sender_and_message(
            {
                "event": {
                    "sender": {"sender_id": {"open_id": "ou_owner"}},
                    "message": raw_msg,
                }
            }
        )
        assert extracted is not None
        inbound = await parse_feishu_multimodal_message(
            extracted, actor_id=actor, attachments=atts
        )
        assert inbound is not None
        inbound = await enrich_feishu_inbound_context(
            inbound, extracted, transport=tx
        )
        adapter = FeishuAdapter(
            scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
        )
        await adapter.handle_event(inbound)
        await sched.drain()

        prompt = provider.requests[-1].messages[-1].content or ""
        assert "先改 A 再改 B" in prompt
        assert "我们把方案改成先改 B" in prompt
        assert "&lt;b&gt;x&lt;/b&gt;" in prompt
        agents = await storage.ledger.get_card_agents("feishu:dm:oc_grp")
        assert agents and agents[0].reply_target is not None
        meta = agents[0].reply_target.metadata
        assert meta.get("reply_to_message_id") == "om_reply_1"
        assert tx.created_cards[0][1] == "om_reply_1"
    finally:
        await sched.close()
        await storage.close()


async def test_r51_r52_r58_doc_link_prehydration_bounded_and_deduped() -> None:
    """R51/R52/R58: 入站飞书文档链接自动预注水标题与 H2，去重、限量、失败不阻塞。"""
    from nika.im.feishu_hydrate import extract_doc_links, hydrate_feishu_docs

    text = (
        "看下 https://xxx.feishu.cn/docx/doxcnABC123 和 "
        "https://xxx.feishu.cn/docx/doxcnABC123?from=copy 还有 "
        "https://xxx.feishu.cn/wiki/wikcnXYZ789 以及 "
        "https://xxx.feishu.cn/docx/doxcnNOPE1 和 "
        "https://xxx.feishu.cn/docx/doxcnLIMIT2"
    )
    links = extract_doc_links(text, limit=3)
    assert [tok for _, tok in links] == [
        "doxcnABC123",
        "wikcnXYZ789",
        "doxcnNOPE1",
    ]

    async def _read(token: str) -> str:
        if token == "doxcnNOPE1":
            raise PermissionError("no access")
        if token == "wikcnXYZ789":
            return "# Wiki 页\n\n## 概览\n内容\n"
        return (
            "# 发布 checklist\n\n背景说明第一段。\n\n"
            "## 灰度步骤\n1. 先发 5%\n\n## 回滚预案\n执行 revert\n"
        )

    hydrated = await hydrate_feishu_docs(text, doc_reader=_read, limit=3)
    assert "[Pre-hydrated Feishu Docs]" in hydrated
    assert "doxcnABC123" in hydrated and "发布 checklist" in hydrated
    assert "灰度步骤" in hydrated and "回滚预案" in hydrated
    assert hydrated.count("发布 checklist") == 1
    assert "暂不可读" in hydrated


async def test_r53_comment_anchor_sliced_from_real_doc() -> None:
    """R53: 评论事件没带 anchor_paragraphs 时，按引用句从文档切出前后 ±2 段。"""
    from nika.im.feishu_hydrate import hydrate_comment_anchor

    doc = "\n\n".join(f"第{i}段内容" for i in range(1, 8))
    doc = doc.replace("第4段内容", "第4段包含需要修改的核心指标口径说明")

    async def _read(token: str) -> str:
        assert token == "doxcn1"
        return doc

    ev = FeishuInboundEvent(
        message_id="om_c1",
        actor_id="ou_owner",
        chat_id="doxcn1",
        doc_token="doxcn1",
        comment_id="cmt_1",
        text="这里改一下",
    )
    enriched = await hydrate_comment_anchor(
        ev, doc_reader=_read, raw_quote="核心指标口径"
    )
    assert len(enriched.anchor_paragraphs) == 5
    assert enriched.anchor_paragraphs[0].startswith("第2段")
    assert "核心指标口径" in enriched.anchor_paragraphs[2]
    assert enriched.anchor_paragraphs[-1].startswith("第6段")


async def test_r54_r56_r59_doc_edit_receipt_and_comment_delivery(
    tmp_path: Path,
) -> None:
    """R54/R56/R59: 文档修改附回执；评论触发只回评论区不往私聊发卡。"""
    from nextloop import FinalMessage

    from nika.contracts import SpecialistId, TaskKind
    from nika.im.feishu import clean_comment_plain_text
    from nika.im.feishu_doc import register_feishu_doc_tools
    from nika.runtime.delivery import TaskDeliveryOwner

    assert (
        clean_comment_plain_text("**加粗** 和 [链接](https://a.com)\n第二行")
        == "加粗 和 链接 (https://a.com)\n第二行"
    )

    class _MemDoc:
        def __init__(self) -> None:
            self.md = "# T\n\n## 旧章节\n旧内容\n"

        async def read_doc(self, token: str) -> str:
            return self.md

        async def write_doc(self, token: str, markdown: str) -> None:
            self.md = markdown

    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, _MemDoc())
    from nika.contracts import SessionIdentity

    ident = SessionIdentity(
        "s_doc", "t_doc", SpecialistId.DOC_RESEARCH, TaskKind.INGRESS, 0
    )
    scoped = runtime.scope(ident, frozenset({"feishu_doc"}))
    from nextloop import ToolCall

    doc_args = {
        "action": "replace_section",
        "doc_token": "doxcn1",
        "heading": "旧章节",
        "content": "新内容",
    }
    out = await scoped.execute(
        ToolCall("c1", "feishu_doc", json.dumps(doc_args)),
        doc_args,
        session_id="s_doc",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert "Updated" in str(getattr(out, "content", ""))
    receipts = runtime.get_wiki_receipts("s_doc")
    assert any("📄 Doc: doxcn1" in r and "旧章节" in r for r in receipts)

    storage = build_ledger_store(tmp_path / "r54.db")
    tx = RecordedFeishuTransport()
    deps = make_scheduler_deps(
        storage, StaticModelProvider(), runtime, feishu_transport=tx
    )
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:cmt_1",
                source="feishu_comment",
                thread_key="feishu:comment:doxcn1:cmt_1",
                prompt="改一下",
                reply_target=ReplyTarget(
                    kind=ReplyKind.FEISHU_COMMENT,
                    channel_id="doxcn1",
                    doc_token="doxcn1",
                    comment_id="cmt_1",
                    metadata={"comment_id": "cmt_1"},
                ),
            )
        )
        assert dec.task is not None
        runtime.record_wiki_receipt(dec.task.session_id, receipts[0])
        await TaskDeliveryOwner(dec.task, deps).deliver(
            FinalMessage(
                final_message_id="fm1",
                session_id=dec.task.session_id,
                turn=1,
                step=1,
                content="已改好",
            )
        )
        assert len(tx.comment_replies) == 1
        assert "📄 Doc: doxcn1" in tx.comment_replies[0][2]
        assert tx.created_cards == []
    finally:
        await storage.close()


def test_r55_wiki_unchanged_receipt_uses_canonical_rev_format() -> None:
    """R55: Wiki 未变更回执也保持 `📝 Wiki: repo:path · rev <sha>` 锚点位置一致。"""
    import re

    receipt = "📝 Wiki: 0h:projects/nika.md · rev a1b2c3d (unchanged)"
    assert re.search(r"^📝 Wiki: .+ · rev [0-9a-f]+", receipt)
    from nika.memory.wiki import format_unchanged_receipt

    actual = format_unchanged_receipt("0h", "projects/nika.md", "a1b2c3d")
    assert actual == receipt


def test_r61_r62_r63_r64_feishu_markdown_adapter_and_chunking() -> None:
    """R61–R64: 宽表转列表、HTML 清理、长代码折叠面板、超长安全分片。"""
    from nika.im.feishu import build_cardkit2_payload
    from nika.im.feishu_markdown import adapt_feishu_markdown, chunk_feishu_text

    wide_table = (
        "| 方案 | 延迟 | 复杂度 | 推荐 |\n"
        "| --- | --- | --- | --- |\n"
        "| A | 10ms | 低 | 是 |\n"
        "| B | 50ms | 高 | 否 |"
    )
    adapted = adapt_feishu_markdown(wide_table)
    assert "| --- |" not in adapted.body
    assert "方案" in adapted.body and "延迟" in adapted.body

    html_in = "第一行<br>第二行<details><summary>更多细节</summary>里面的话</details>"
    cleaned = adapt_feishu_markdown(html_in).body
    assert "<br>" not in cleaned and "<details>" not in cleaned
    assert "第一行\n第二行" in cleaned
    assert "更多细节" in cleaned and "里面的话" in cleaned

    code_lines = "\n".join(f"line_{i} = {i}" for i in range(25))
    long_code = f"看看这个：\n```python\n{code_lines}\n```"
    code_adapted = adapt_feishu_markdown(long_code)
    assert code_adapted.panels
    assert "25" in code_adapted.panels[0][0]
    assert "line_24 = 24" in code_adapted.panels[0][1]
    card = build_cardkit2_payload(
        code_adapted.body, panels=code_adapted.panels, thread_key="tk"
    )
    tags = [el["tag"] for el in card["body"]["elements"]]
    assert "collapsible_panel" in tags

    big = "段落一。\n\n```py\ncode1\ncode2\n```\n\n" + ("很长的段落。" * 300)
    chunks = chunk_feishu_text(big, limit=400)
    assert len(chunks) >= 2
    for ch in chunks:
        assert ch.count("```") % 2 == 0


async def test_r65_r67_telemetry_footer_and_receipt_placement(
    tmp_path: Path,
) -> None:
    """R65/R67: 最终卡片底部 note 展示耗时/步数/缓存与回执，正文保持干净。"""
    from nextloop import FinalMessage, TimingSource, TurnTrace

    from nika.core.progress import format_turn_telemetry

    trace = TurnTrace(
        session_id="s1",
        turn=1,
        status="succeeded",
        step_count=4,
        model_call_count=4,
        tool_call_count=3,
        rejected_batch_count=0,
        compaction_count=0,
        usage=__import__("nextloop", fromlist=["ModelUsage"]).ModelUsage(
            input_tokens=1000, output_tokens=200, cached_input_tokens=910
        ),
        final_content="done",
        final_message_id="fm1",
        error=None,
        recovered=False,
        started_at=None,
        ended_at=None,
        duration_ms=12400.0,
        timing_source=TimingSource.MEASURED,
    )
    footer = format_turn_telemetry(trace)
    assert "12.4s" in footer and "4 步" in footer and "91%" in footer

    tx = RecordedFeishuTransport()
    storage = build_ledger_store(tmp_path / "r65.db")
    runtime = NikaToolRuntime()
    deps = make_scheduler_deps(
        storage, StaticModelProvider(), runtime, feishu_transport=tx
    )
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:om_r65",
                source="feishu_dm",
                thread_key="feishu:dm:oc_r65",
                prompt="hi",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r65"),
            )
        )
        assert dec.task is not None
        runtime.record_wiki_receipt(
            dec.task.session_id, "📝 Wiki: 0h:a.md · rev abc1234"
        )
        await TaskDeliveryOwner(dec.task, deps).deliver(
            FinalMessage(
                final_message_id="fm1",
                session_id=dec.task.session_id,
                turn=1,
                step=1,
                content="搞定了。",
            )
        )
        assert tx.last_footer
        assert "📝 Wiki: 0h:a.md" in tx.last_footer
        assert "📝 Wiki" not in tx.final_card_texts[-1]
    finally:
        await storage.close()


async def test_r71_r79_outbound_attachments_web_and_feishu(
    tmp_path: Path,
) -> None:
    """R71–R79: 产出图片/文件落库广播 Web 预览，飞书上传图片/文件并防路径越界。"""
    from nextloop import FinalMessage

    from nika.im.outbound import collect_outbound_files

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    chart = scratch / "chart.png"
    chart.write_bytes(b"\x89PNG\r\n\x1a\nchart")
    report = scratch / "report.pdf"
    report.write_bytes(b"%PDF-1.4\nreport")
    secret_outside = tmp_path / "outside.png"
    secret_outside.write_bytes(b"secret")

    reply = (
        f"图和报告都好了。[chart.png]({chart}) 和 [report.pdf]({report})，"
        f"再贴一次 [chart2.png]({chart})，还有越界的 [bad.png]({secret_outside})"
    )
    files = collect_outbound_files(
        reply, (), allowed_roots=(scratch,), max_bytes=1024
    )
    assert [p.name for p in files] == ["chart.png", "report.pdf"]

    storage = build_ledger_store(tmp_path / "r71.db")
    from nika.core.attachments import AttachmentStore

    atts = AttachmentStore(tmp_path / "atts")
    tx = RecordedFeishuTransport()
    bus = OutputEventBus(storage.ledger)
    deps = make_scheduler_deps(
        storage, StaticModelProvider(), NikaToolRuntime(), feishu_transport=tx
    )
    deps.event_bus = bus
    deps.attachments = atts
    deps.outbound_roots = (scratch,)
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:om_r71",
                source="feishu_dm",
                thread_key="feishu:dm:oc_r71",
                prompt="画个图",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r71"),
            )
        )
        assert dec.task is not None
        await TaskDeliveryOwner(dec.task, deps).deliver(
            FinalMessage(
                final_message_id="fm_r71",
                session_id=dec.task.session_id,
                turn=1,
                step=1,
                content=reply,
            )
        )
        events = await bus.replay("feishu:dm:oc_r71")
        att_events = [e for e in events if e.kind == "attachment"]
        assert len(att_events) == 2
        urls = [e.payload["url"] for e in att_events]
        assert all(u.startswith("/api/attachments/") for u in urls)

        assert len(tx.sent_images) == 1
        assert tx.sent_images[0][1] == b"\x89PNG\r\n\x1a\nchart"
        assert len(tx.sent_files) == 1
        assert tx.sent_files[0][1] == "report.pdf"
        assert "📎 chart.png" in tx.last_footer
        assert "📎 report.pdf" in tx.last_footer
    finally:
        await storage.close()


def test_r78_svg_sent_as_file_not_broken_image() -> None:
    """R78: SVG 在飞书按文件发送，避免 image_key 不支持导致丢图。"""
    from nika.im.outbound import is_native_feishu_image

    assert is_native_feishu_image("a.png", "image/png") is True
    assert is_native_feishu_image("a.svg", "image/svg+xml") is False


def test_r81_r82_error_humanization_and_secret_redaction() -> None:
    """R81/R82: 限流/超时/鉴权/未知错误说人话，且绝不把密钥发到聊天卡片。"""
    from nika.error_view import humanize_error, redact_error_text

    fake_key = "sk-" + "FAKEKEY123456789"
    raw = f"ProviderError: HTTP 401 invalid api_key={fake_key} Bearer tok_xyz123"
    msg, detail = humanize_error(raw)
    assert "凭证" in msg
    assert fake_key not in detail and "tok_xyz" not in detail
    assert fake_key not in redact_error_text(raw)

    rate_msg, _ = humanize_error("HTTP 429 rate limit exceeded")
    assert "限流" in rate_msg
    timeout_msg, _ = humanize_error("ReadTimeout: request timed out")
    assert "超时" in timeout_msg
    unknown_msg, _ = humanize_error("RuntimeError: provider exploded")
    assert unknown_msg.startswith("💥")


async def test_r83_r89_stop_is_not_error_and_failure_has_retry(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    """R83/R89: 主动停止不再发 ERROR 卡；失败卡片人话化并带「重试」按钮。"""
    from nextloop import TurnOutcome, TurnStatus

    storage = build_ledger_store(tmp_path / "r83.db")
    tx = RecordedFeishuTransport()
    deps = make_scheduler_deps(
        storage, StaticModelProvider(), NikaToolRuntime(), feishu_transport=tx
    )
    sched = NikaScheduler(deps)
    # Drive _run_task manually below; avoid racing the ingest background runner.
    monkeypatch.setattr(sched, "_spawn_runner", lambda _task: None)
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="feishu:om_r83",
                source="feishu_dm",
                thread_key="feishu:dm:oc_r83",
                prompt="干活",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r83"),
            )
        )
        task = (await storage.ledger.get_card_agents("feishu:dm:oc_r83"))[0]

        async def _cancel(ctx: Any) -> TurnOutcome:
            return TurnOutcome(
                status=TurnStatus.CANCELLED,
                session_id=ctx.session_id,
                turn=1,
                step=1,
                error="Turn cancelled",
            )

        monkeypatch.setattr(sched._loop, "run", _cancel)
        await sched._run_task(task, None)
        assert all("ERROR:" not in s[4] for s in tx.action_card_states)
        assert all(s[2] != "error" for s in tx.action_card_states)

        await sched.ingest(
            IngressEnvelope(
                event_id="feishu:om_r83_2",
                source="feishu_dm",
                thread_key="feishu:dm:oc_r83",
                prompt="再来一次",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r83"),
            )
        )
        task2 = (await storage.ledger.get_card_agents("feishu:dm:oc_r83"))[0]

        fake_secret = "sk-" + "FAKESECRET123456"

        async def _boom(ctx: Any) -> TurnOutcome:
            raise RuntimeError(f"HTTP 429 rate limit key={fake_secret}")

        monkeypatch.setattr(sched._loop, "run", _boom)
        import pytest

        with pytest.raises(RuntimeError, match="429"):
            await sched._run_task(task2, None)
        last = tx.action_card_states[-1]
        assert last[2] == "error"
        assert "限流" in last[4]
        assert fake_secret not in last[4]
        from nika.im.feishu import CardMeta, _encode_action_card

        err_meta = CardMeta(thread_key="feishu:dm:oc_r83", state="error")
        card_json = _encode_action_card(last[4], err_meta)
        assert "重试" in card_json
    finally:
        await sched.close()
        await storage.close()


async def test_r84_r86_interrupted_card_resume_button_and_control(
    tmp_path: Path,
) -> None:
    """R84–R86: 中断卡片渲染「一键续跑」按钮，点击走 RESUME 控制真正拉起续跑。"""
    from nika.contracts import TaskStatus
    from nika.im.feishu import CardMeta, _encode_action_card

    tk = "feishu:dm:oc_r84"
    card_json = _encode_action_card(
        "执行中断", CardMeta(thread_key=tk, state="interrupted")
    )
    assert "一键续跑" in card_json

    ctl = parse_lark_card_action(
        {
            "event": {
                "operator": {"open_id": "ou_owner"},
                "action": {"value": {"action": "resume", "thread_key": tk}},
            }
        }
    )
    assert ctl is not None and ctl.action == ControlActionKind.RESUME

    storage = build_ledger_store(tmp_path / "r84.db")
    provider = StaticModelProvider("续跑完成")
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:om_r84_start",
                source="feishu_dm",
                thread_key=tk,
                prompt="原始长任务",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_r84"),
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        await storage.ledger.set_task_status(tid, TaskStatus.RUNNING)
        await storage.ledger.set_task_status(tid, TaskStatus.INTERRUPTED)

        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.RESUME,
                thread_key=tk,
                source="feishu_card",
            )
        )
        assert res["ok"] is True
        await sched.drain()
        sent = provider.requests[-1].messages[-1].content or ""
        assert "续跑" in sent and "原始长任务" in sent
    finally:
        await sched.close()
        await storage.close()


def test_r87_pocket_escalation_carries_source_header() -> None:
    """R87: Pocket 升级飞书通知带来源标题与 todo_id，默认完成仍保持静默。"""
    from nika.im.pocket import _should_escalate, format_pocket_escalation

    target = ReplyTarget(
        kind=ReplyKind.POCKET_CALLBACK,
        callback_url="https://pocket.local/cb",
        callback_token="tok",
        notify_channel_id="oc_dm",
        metadata={"todo_id": "todo_42"},
    )
    from nika.im.pocket import PocketCallbackNotice

    normal = PocketCallbackNotice(target, "跑完了", "")
    assert _should_escalate(normal) is False
    alert = PocketCallbackNotice(target, "到点提醒开会", "reminder")
    assert _should_escalate(alert) is True
    rendered = format_pocket_escalation(alert)
    assert "Pocket" in rendered and "todo_42" in rendered
    assert "到点提醒开会" in rendered


def test_r95_card_payload_size_guard() -> None:
    """R95: 折叠面板与步骤行有界，单卡片 JSON 不超飞书 30KB 上限。"""
    from nika.im.feishu import build_cardkit2_payload

    huge_panel = ("超大附件预览", "x" * 40000)
    card = build_cardkit2_payload(
        "正文",
        steps=[f"步骤 {i} " + "y" * 200 for i in range(80)],
        panels=[huge_panel],
        thread_key="tk",
    )
    raw = json.dumps(card, ensure_ascii=False)
    assert len(raw.encode("utf-8")) < 28_000


def test_r99_hundred_round_matrix_is_complete() -> None:
    """R99: 100 轮矩阵恰好包含 R01–R100，每轮均有四维评分变化与验证锚点。"""
    import re
    from pathlib import Path

    doc = (
        Path(__file__).resolve().parent.parent
        / "docs"
        / "design"
        / "im-ux-100-rounds.md"
    ).read_text(encoding="utf-8")
    rows = re.findall(r"^\| (R\d{2,3}) \| .*$", doc, re.MULTILINE)
    expected = [f"R{i:02d}" for i in range(1, 101)]
    assert rows == expected
    for line in doc.splitlines():
        if re.match(r"^\| R\d{2,3} \|", line):
            cells = [c.strip() for c in line.strip("|").split("|")]
            assert len(cells) == 6
            assert "→" in cells[4]
            assert cells[5]


async def test_final_c1_vision_preserves_tools_history_and_tool_response(
    tmp_path: Path,
) -> None:
    """C1: 视觉请求保留 tools、历史 tool_calls/tool_call_id，并解析工具调用响应。"""
    import httpx
    from nextloop import (
        CandidateRequest,
        FinishReason,
        Message,
        ToolCall,
        ToolEffect,
        ToolExecutionMode,
        ToolSpec,
    )

    from nika.models.models import VisionModelProvider

    img = tmp_path / "err.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nerr")
    captured: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_2",
                                    "type": "function",
                                    "function": {
                                        "name": "bash",
                                        "arguments": '{"command": "ls"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    spec = ToolSpec(
        name="bash",
        description="run",
        parameters={
            "type": "object",
            "properties": {"command": {"type": "string"}},
        },
        mode=ToolExecutionMode.EXCLUSIVE,
        effect=ToolEffect.NON_IDEMPOTENT,
    )
    first_call = ToolCall("call_1", "read", '{"path":"a.py"}')
    att_line = f"- image:a1 (err.png, image/png, path={img})"
    req = CandidateRequest(
        session_id="s_c1",
        turn=1,
        step=2,
        messages=(
            Message(role="user", content="第一步"),
            Message(role="assistant", content="", tool_calls=(first_call,)),
            Message(
                role="tool",
                content="file body",
                tool_call_id="call_1",
                name="read",
            ),
            Message(role="user", content=f"修一下\n\n[Attachments]\n{att_line}"),
        ),
        tools=(spec,),
    )
    try:
        vis = VisionModelProvider(
            StaticModelProvider(),
            vision=True,
            protocol="openai",
            base_url="https://api.example.com/v1",
            api_key="k",
            model_id="m",
            http=http,
        )
        resp = await vis.complete(req, attempt=1, cancel=asyncio.Event())
        body = captured[0]
        assert body["tools"][0]["function"]["name"] == "bash"
        roles = [m["role"] for m in body["messages"]]
        assert roles == ["user", "assistant", "tool", "user"]
        assert body["messages"][1]["tool_calls"][0]["id"] == "call_1"
        assert body["messages"][2]["tool_call_id"] == "call_1"
        assert isinstance(body["messages"][3]["content"], list)
        assert resp.finish_reason == FinishReason.TOOL_CALLS
        assert resp.tool_calls[0].name == "bash"
    finally:
        await http.aclose()


async def test_final_c2_cli_real_schema_text_post_media_and_reply(
    tmp_path: Path,
) -> None:
    """C2: 真实 lark-cli schema：{开头文本不丢、reply_to 映射、媒体补拉 key。"""
    from nika.core.attachments import AttachmentStore
    from nika.im.feishu_live import (
        _normalize_lark_cli_message,
        parse_cli_inbound_with_transport,
    )

    raw_json_text = _normalize_lark_cli_message(
        {
            "message_id": "om_j",
            "chat_id": "oc_1",
            "sender_id": "ou_1",
            "message_type": "text",
            "content": '{"foo": 1}',
            "reply_to": "om_parent_1",
        }
    )
    assert raw_json_text is not None
    m = raw_json_text["event"]["message"]
    assert json.loads(m["content"]) == {"text": '{"foo": 1}'}
    assert m["parent_id"] == "om_parent_1"

    class _RawTx(RecordedFeishuTransport):
        async def get_message_raw(self, message_id: str) -> dict[str, Any]:
            if message_id == "om_post":
                post_body = {"content": [[{"tag": "text", "text": "富文本正文"}]]}
                return {
                    "message_id": "om_post",
                    "chat_id": "oc_1",
                    "msg_type": "post",
                    "body": {"content": json.dumps(post_body)},
                }
            return {
                "message_id": "om_img",
                "chat_id": "oc_1",
                "msg_type": "image",
                "body": {"content": json.dumps({"image_key": "img_real_1"})},
            }

        async def fetch_resource(
            self, message_id: str, file_key: str
        ) -> tuple[bytes, str, str]:
            del message_id
            assert file_key == "img_real_1"
            return b"pngbytes", "real.png", "image/png"

    tx = _RawTx()
    atts = AttachmentStore(tmp_path / "cli_atts")
    post_ev = _normalize_lark_cli_message(
        {
            "message_id": "om_post",
            "chat_id": "oc_1",
            "sender_id": "ou_1",
            "message_type": "post",
            "content": "富文本正文",
        }
    )
    assert post_ev is not None
    post_in = await parse_cli_inbound_with_transport(
        post_ev["event"]["message"],
        actor_id="ou_1",
        transport=tx,
        attachments=atts,
    )
    assert post_in is not None and post_in.text == "富文本正文"

    img_ev = _normalize_lark_cli_message(
        {
            "message_id": "om_img",
            "chat_id": "oc_1",
            "sender_id": "ou_1",
            "message_type": "image",
            "content": "[图片]",
        }
    )
    assert img_ev is not None
    img_in = await parse_cli_inbound_with_transport(
        img_ev["event"]["message"],
        actor_id="ou_1",
        transport=tx,
        attachments=atts,
    )
    assert img_in is not None and len(img_in.attachments) == 1
    assert img_in.attachments[0].filename == "real.png"


def test_final_c3_card2_form_names_caption_footer_and_utf8_budget() -> None:
    """C3: Card 2.0 表单按钮唯一 name、notation 页脚、UTF-8 字节预算与超大错误码。"""
    from nika.im.feishu import _is_permanent_card_error, build_cardkit2_payload

    card = build_cardkit2_payload(
        "等你拍板",
        thread_key="tk",
        state="need_decision",
        approval_id="t1",
        footer="🐾 1.0s · 1 步",
    )
    form = next(el for el in card["body"]["elements"] if el["tag"] == "form")
    btns = [el for el in form["elements"] if el["tag"] == "button"]
    assert len(btns) == 2
    names = [b.get("name") for b in btns]
    assert all(names) and len(set(names)) == 2
    assert all(el["tag"] != "note" for el in card["body"]["elements"])
    caption = card["body"]["elements"][-1]
    assert caption["tag"] == "markdown" and caption["text_size"] == "notation"

    cjk_card = build_cardkit2_payload(
        "正文",
        steps=["步骤：读取配置文件并检查缓存前缀稳定性……" * 12 for _ in range(40)],
        panels=[("长代码", "中文注释行\n" * 4000)],
        thread_key="tk",
    )
    raw_bytes = json.dumps(cjk_card, ensure_ascii=False).encode("utf-8")
    assert len(raw_bytes) < 28_000
    too_large = RuntimeError("code=230025 card too large")
    assert _is_permanent_card_error(too_large) is True
    assert _is_permanent_card_error(RuntimeError("code=19036")) is True


def test_final_c4_redact_env_headers_dicts_urls() -> None:
    """C4: 环境变量/请求头/字典/URL 参数密钥全脱敏。"""
    from nika.error_view import redact_error_text

    secrets = (
        "envsecret123456",
        "headersecret123456",
        "dictsecret123456",
        "ghp_abcdef1234567890",
        "querysecret123456",
    )
    samples = [
        f"OPENAI_API_KEY={secrets[0]}",
        f"x-api-key: {secrets[1]}",
        f"{{'api_key': '{secrets[2]}'}}",
        f"token: {secrets[3]}",
        f"https://api.example.com/v1?key={secrets[4]}",
    ]
    for sample in samples:
        red = redact_error_text(sample)
        for needle in secrets:
            assert needle not in red, f"leaked {needle} in {red}"


async def test_final_i1_sync_keeps_steps_footer_clears_notes() -> None:
    """I1: 状态同步保留步骤/页脚；新卡片不带旧横幅；终态后迟到进度不回跳。"""
    from nika.core.progress import StepTracker

    tk = "feishu:dm:oc_i1"
    tx = RecordedFeishuTransport()
    listener = FeishuStateSyncListener(
        bus=OutputEventBus.__new__(OutputEventBus), transport=tx
    )
    card = LiveStatusCardSession(
        transport=tx, channel_id="oc_i1", thread_key=tk, card_sync=listener
    )
    card.steps_board.register("s1", StepTracker(), "main")
    card.footer_provider = lambda: "🐾 1.0s"
    await card.emit_progress("干活中")
    assert card.card_id is not None
    listener.register_card(tk, card.card_id)
    await listener.handle_event(
        _sync_event(tk, "switched", source="dispatch", specialist="coder")
    )
    assert tx.last_footer == "🐾 1.0s"

    await listener.handle_event(
        _sync_event(tk, "stopped", source="web", seq=2)
    )
    count_after_stop = len(tx.patched_cards)
    card.last_patch_at = -999.0
    await card.emit_progress("迟到的 running")
    await card.flush_progress()
    assert len(tx.patched_cards) == count_after_stop

    card2 = LiveStatusCardSession(
        transport=tx, channel_id="oc_i1", thread_key=tk, card_sync=listener
    )
    await card2.emit_progress("新任务开始")
    assert "停止执行" not in tx.created_cards[-1][2]
    assert "切换对话焦点" not in tx.created_cards[-1][2]


async def test_final_i2_double_decide_notice_and_concurrent_serialization(
    tmp_path: Path,
) -> None:
    """I2: 重复拍板有 NOTICE；飞书+Web 并发拍板串行化，不重复批准或误取消。"""
    from nika.contracts import ReportStatus, TaskStatus

    storage = build_ledger_store(tmp_path / "i2.db")
    bus = OutputEventBus(storage.ledger)
    provider = StaticModelProvider("ok")
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    deps.event_bus = bus
    sched = NikaScheduler(deps)
    try:
        tk = "feishu:dm:oc_i2"
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="e1",
                source="feishu_dm",
                thread_key=tk,
                prompt="push",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_i2"),
            )
        )
        assert dec.task is not None
        await storage.ledger.record_report(
            dec.task.task_id, ReportStatus.NEED_DECISION, "ok?"
        )
        await storage.ledger.set_task_status(
            dec.task.task_id, TaskStatus.NEED_DECISION
        )

        approve = ControlAction(
            action=ControlActionKind.DECIDE,
            thread_key=tk,
            source="web",
            decision="approve",
        )
        reject = ControlAction(
            action=ControlActionKind.DECIDE,
            thread_key=tk,
            source="feishu_card",
            decision="reject",
        )
        notices: list[OutputEvent] = []
        async with bus.subscribe(tk) as q:
            results = await asyncio.gather(
                sched.apply_control(approve),
                sched.apply_control(reject),
            )
            await sched.drain()
            while not q.empty():
                ev = q.get_nowait()
                is_notice = (
                    ev.kind == "state_sync"
                    and ev.payload.get("state") == "notice"
                )
                if is_notice:
                    notices.append(ev)
        oks = [r["ok"] for r in results]
        assert sorted(oks) == [False, True]
        assert len(notices) == 1
        last_prompt = provider.requests[-1].messages[-1].content or ""
        assert "Decision" in last_prompt
    finally:
        await sched.close()
        await storage.close()


def test_final_i4_cli_card_action_preserves_form_value() -> None:
    """I4: lark-cli 卡片回调保留 form_value JSON 字符串。"""
    from nika.im.feishu_live import _normalize_lark_cli_card_action

    action_val = json.dumps(
        {"action": "decide", "decision": "approve", "thread_key": "tk"}
    )
    norm = _normalize_lark_cli_card_action(
        {
            "operator_id": "ou_1",
            "action_value": action_val,
            "form_value": json.dumps({"note": "先备份再推"}),
        }
    )
    assert norm is not None
    ctl = parse_lark_card_action(norm)
    assert ctl is not None and ctl.text == "先备份再推"


async def test_final_i5_web_step_events_include_settled_tool_outcomes(
    tmp_path: Path,
) -> None:
    """I5: Web-only 任务在工具结束后收到带 done/is_error/duration_ms 的步骤。"""
    from dataclasses import replace

    from nextloop import (
        Completed,
        ToolCall,
        ToolEffect,
        ToolExecutionMode,
        ToolSpec,
    )

    from nika.contracts import SpecialistId

    storage = build_ledger_store(tmp_path / "i5.db")
    bus = OutputEventBus(storage.ledger)
    runtime = NikaToolRuntime()
    runtime.register(
        ToolSpec(
            name="noop",
            description="d",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        lambda args, ctx: Completed("ok"),
        roles=["main"],
    )
    provider = StaticModelProvider(
        ModelResponse(
            tool_calls=(ToolCall("c1", "noop", "{}"),),
            finish_reason=FinishReason.TOOL_CALLS,
        ),
        "all done",
    )
    deps = make_scheduler_deps(storage, provider, runtime)
    deps.packs = {
        SpecialistId.MAIN: replace(
            deps.packs[SpecialistId.MAIN], tools=frozenset({"noop"})
        )
    }
    deps.event_bus = bus
    sched = NikaScheduler(deps)
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="w1",
                source="web",
                thread_key="web:i5",
                prompt="go",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        events = await bus.replay("web:i5")
        settled = [
            t
            for e in events
            if e.kind == "step"
            for t in (e.payload.get("tools") or [])
            if t.get("done")
        ]
        assert settled and settled[0]["name"] == "noop"
        assert settled[0]["is_error"] is False
        assert settled[0]["duration_ms"] is not None
    finally:
        await sched.close()
        await storage.close()


async def test_cli_bridge_degrades_when_card_unsubscribed() -> None:
    """Ops resilience: card.action.trigger 未订阅退出时，im.message.receive_v1 保持存活。"""
    import io
    from typing import cast

    from nika.im.feishu_live import CliEventProcessFactory, FeishuCliEventBridge

    class _MsgProc:
        def __init__(self) -> None:
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(
                json.dumps(
                    {
                        "message_id": "om_deg",
                        "chat_id": "oc_1",
                        "sender_id": "ou_1",
                        "chat_type": "p2p",
                        "content": "hello",
                    }
                )
                + "\n"
            )
            self.stderr = io.StringIO(
                "[event] ready event_key=im.message.receive_v1\n"
            )
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = -15

    class _FailCardProc:
        def __init__(self) -> None:
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO(
                '{"ok": false, "error": {"subtype": "failed_precondition"}}\n'
            )
            self.returncode: int | None = 2

        def poll(self) -> int | None:
            return 2

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 2

        def terminate(self) -> None:
            self.returncode = 2

    procs = {
        "im.message.receive_v1": _MsgProc(),
        "card.action.trigger": _FailCardProc(),
    }
    got: list[Mapping[str, Any]] = []
    received = asyncio.Event()

    async def _on_msg(p: Mapping[str, Any]) -> None:
        got.append(p)
        received.set()

    async def _on_card(p: Mapping[str, Any]) -> None:
        del p

    bridge = FeishuCliEventBridge(
        on_message=_on_msg,
        on_card_action=_on_card,
        process_factory=cast(CliEventProcessFactory, lambda k: procs[k]),
    )
    bridge.start(asyncio.get_running_loop())
    try:
        await asyncio.wait_for(received.wait(), timeout=3.0)
        for _ in range(60):
            if bridge.connected:
                break
            await asyncio.sleep(0.05)
        assert bridge.connected is True
        assert bridge.card_actions_ready is False
        assert len(got) == 1
    finally:
        bridge.stop()


async def test_model_switch_store_and_routing_provider_next_turn(
    tmp_path: Path,
) -> None:
    """切模型持久化到 ModelRouteStore，下一轮生效且重启不丢。"""
    from nika.config import ModelEntry
    from nika.model_routes import ModelRouteStore
    from nika.models.models import RoutingModelProvider

    store = ModelRouteStore(tmp_path / "model_routes.toml")
    calls: list[str] = []

    class _TagProvider:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        async def complete(
            self,
            request: Any,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            calls.append(self.tag)
            return ModelResponse(
                content=self.tag, finish_reason=FinishReason.STOP
            )

    models = {
        "fast": ModelEntry(
            alias="fast", provider="p", model_id="kimi-k3.1-pro"
        ),
        "k28": ModelEntry(
            alias="k28", provider="p", model_id="kimi-k2.8-highspeed"
        ),
    }
    main = RoutingModelProvider(
        models=models,
        backends={"fast": _TagProvider("fast"), "k28": _TagProvider("k28")},
        specialist="main",
        model_alias="fast",
        route_store=store,
    )
    coder = main.for_specialist("coder")

    info = main.describe_models()
    assert info["model"] == "fast" and info["override"] is False
    assert {m["alias"] for m in info["available"]} == {"fast", "k28"}

    switched = coder.switch_model("k28")
    assert switched["model"] == "k28" and switched["override"] is True
    from nextloop import CandidateRequest, Message

    req = CandidateRequest(
        session_id="s",
        turn=1,
        step=1,
        messages=(Message(role="user", content="hi"),),
        tools=(),
    )
    resp = await coder.complete(req, attempt=1, cancel=asyncio.Event())
    assert resp.content == "k28"
    assert coder.model_id == "kimi-k2.8-highspeed"
    assert main.model_id == "kimi-k3.1-pro"

    reloaded = ModelRouteStore(tmp_path / "model_routes.toml")
    assert reloaded.get("coder") == "k28"
    assert main.current_alias() == "fast"

    import pytest

    with pytest.raises(ValueError, match="unknown"):
        main.switch_model("nope")


async def test_feishu_model_slash_command_and_http_api(
    tmp_path: Path,
) -> None:
    """飞书 /model 与 Web /api/threads/{tk}/model 双端切模型并广播状态。"""
    import httpx

    from nika.config import ModelEntry
    from nika.model_routes import ModelRouteStore
    from nika.models.models import RoutingModelProvider
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app

    store = ModelRouteStore(tmp_path / "routes.toml")
    models = {
        "fast": ModelEntry(
            alias="fast", provider="p", model_id="kimi-k3.1-pro"
        ),
        "k28": ModelEntry(
            alias="k28", provider="p", model_id="kimi-k2.8-highspeed"
        ),
    }
    main_router = RoutingModelProvider(
        models=models,
        backends={
            "fast": StaticModelProvider("fast"),
            "k28": StaticModelProvider("k28"),
        },
        specialist="main",
        model_alias="fast",
        route_store=store,
    )
    storage = build_ledger_store(tmp_path / "m.db")
    bus = OutputEventBus(storage.ledger)
    tx = RecordedFeishuTransport()
    deps = make_scheduler_deps(
        storage, main_router, NikaToolRuntime(), feishu_transport=tx
    )
    deps.event_bus = bus
    deps.provider_resolver = lambda role: main_router.for_specialist(
        role, "fast"
    )
    sched = NikaScheduler(deps)
    auth = SingleUserAuth.from_plaintext("pw")
    adapter = FeishuAdapter(
        scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
    )
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=adapter,
            event_bus=bus,
            auth=auth,
            scheduler=sched,
            ledger=storage.ledger,
            model_router=main_router,
        )
    )
    try:
        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_m0",
                actor_id="ou_owner",
                chat_id="oc_m",
                text="/model",
            )
        )
        assert any(
            "kimi-k3.1-pro" in t and "k28" in t
            for _, _, t in tx.created_cards
        )

        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_m1",
                actor_id="ou_owner",
                chat_id="oc_m",
                text="/model k28",
            )
        )
        assert store.get("main") == "k28"
        assert any("kimi-k2.8-highspeed" in t for _, _, t in tx.created_cards)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            tok = auth.login("127.0.0.1", "pw").token
            client.cookies.set("nika_session", tok)
            r_get = await client.get("/api/threads/feishu:dm:oc_m/model")
            assert r_get.status_code == 200
            assert r_get.json()["model"] == "k28"

            r_post = await client.post(
                "/api/threads/feishu:dm:oc_m/model", json={"model": "fast"}
            )
            assert r_post.status_code == 200 and r_post.json()["ok"] is True
            assert store.get("main") == "fast"
    finally:
        await sched.close()
        await storage.close()


def test_auth_cli_accepts_six_digit_pin(tmp_path: Path) -> None:
    """本地单用户 PIN 允许 6 位（739104），仍拒绝过短口令。"""
    import argparse

    import pytest

    from nika.ops import _cmd_auth
    from nika.web.auth import SingleUserAuth

    ns = argparse.Namespace(
        home=str(tmp_path), password="739104", auth_action="init"
    )
    assert _cmd_auth(ns, {}) == 0
    auth = SingleUserAuth.from_file(tmp_path / "auth.json")
    assert auth.login("127.0.0.1", "739104").token

    bad = argparse.Namespace(
        home=str(tmp_path), password="123", auth_action="init"
    )
    with pytest.raises(ValueError, match="6"):
        _cmd_auth(bad, {})


def test_telemetry_synthesized_before_turn_end() -> None:
    """单步回复在 TURN_END 落库前也能从 ModelCallTrace 合成耗时/缓存页脚。"""
    from nextloop import ModelCallTrace, ModelUsage, TimingSource

    from nika.core.progress import telemetry_from_traces

    call = ModelCallTrace(
        session_id="s",
        turn=1,
        step=1,
        attempt=1,
        purpose="inference",
        model="m",
        status="success",
        started_at=None,
        ended_at=None,
        duration_ms=2350.0,
        timing_source=TimingSource.MEASURED,
        finish_reason="stop",
        output="ok",
        usage=ModelUsage(
            input_tokens=500, output_tokens=30, cached_input_tokens=400
        ),
        tool_call_count=0,
        error=None,
        retryable=None,
        code=None,
    )
    footer = telemetry_from_traces([call], elapsed_ms=2350.0)
    assert "2.4s" in footer and "1 步" in footer and "80%" in footer


async def test_telemetry_reads_recovery_log_and_shows_model() -> None:
    """遥测必须读完整事件流 load_recovery（load_surface 不含 attempt/turn）。"""
    from nextloop import Event, EventType, NewEvent

    from nika.core.progress import latest_turn_telemetry

    events = [
        NewEvent(event_type=EventType.TURN_START, turn=1, step=0),
        NewEvent(event_type=EventType.STEP_START, turn=1, step=1),
        NewEvent(
            event_type=EventType.ASSISTANT_ATTEMPT,
            turn=1,
            step=1,
            attempt=1,
            payload={
                "status": "started",
                "purpose": "inference",
                "model": "kimi-k2.8-highspeed",
            },
        ),
        NewEvent(
            event_type=EventType.ASSISTANT_ATTEMPT,
            turn=1,
            step=1,
            attempt=1,
            payload={
                "status": "success",
                "purpose": "inference",
                "model": "kimi-k2.8-highspeed",
                "finish_reason": "stop",
                "output": "ok",
                "duration_ms": 1513.0,
                "tool_call_count": 0,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "cached_input_tokens": 0,
                },
            },
        ),
        NewEvent(
            event_type=EventType.STEP_END,
            turn=1,
            step=1,
            payload={"status": "final"},
        ),
        NewEvent(
            event_type=EventType.TURN_END,
            turn=1,
            step=1,
            payload={"status": "succeeded", "final_message_id": None},
        ),
    ]

    persisted = [
        Event(
            session_id="s",
            seq=seq,
            turn=ev.turn,
            step=ev.step,
            attempt=ev.attempt,
            writer_epoch=1,
            event_id=ev.event_id,
            event_type=ev.event_type,
            surface_op=ev.surface_op,
            payload=ev.payload,
            occurred_at=(
                "2026-12-04T00:00:00+00:00"
                if seq <= 3
                else "2026-12-04T00:00:01.513+00:00"
            ),
        )
        for seq, ev in enumerate(events, 1)
    ]

    class _SurfaceOnlyStore:
        async def load_surface(self, session_id: str) -> list[Any]:
            del session_id
            return []

        async def load_recovery(self, session_id: str) -> Sequence[Event]:
            assert session_id == "s"
            return persisted

    footer = await latest_turn_telemetry(_SurfaceOnlyStore(), "s")
    assert footer.startswith("🐾")
    assert "1.5s" in footer and "1 步" in footer
    assert "kimi-k2.8-highspeed" in footer
    assert "缓存 0%" not in footer


def test_model_catalog_store_roundtrip_and_validation(tmp_path: Path) -> None:
    """模型目录原子落盘（0600）、增删改与默认模型持久化、非法输入拒绝。"""
    import os

    import pytest

    from nika.model_catalog import CatalogEntry, ModelCatalogStore

    path = tmp_path / "model_catalog.toml"
    store = ModelCatalogStore(path)
    empty = store.load()
    assert empty.entries == {} and empty.default == ""

    entry = CatalogEntry(
        alias="k3",
        provider="free_tokens",
        model_id="kimi-k3",
        vision=True,
        fallback="fast",
        input_cost_per_1m=1.5,
        output_cost_per_1m=6.0,
    )
    store.upsert(entry)
    store.set_default("k3")
    assert (os.stat(path).st_mode & 0o777) == 0o600

    reloaded = ModelCatalogStore(path).load()
    assert reloaded.entries == {"k3": entry}
    assert reloaded.default == "k3"
    assert reloaded.removed == frozenset()

    store.remove("k3")
    after_rm = store.load()
    assert "k3" not in after_rm.entries
    assert "k3" in after_rm.removed
    assert after_rm.default == ""

    with pytest.raises(ValueError, match="alias"):
        store.upsert(
            CatalogEntry(alias="bad alias!", provider="p", model_id="m")
        )
    with pytest.raises(ValueError, match="model_id"):
        store.upsert(CatalogEntry(alias="ok", provider="p", model_id="  "))

    dotted = CatalogEntry(
        alias="gpt-6.2-sol", provider="free_tokens", model_id="gpt-6.2-sol"
    )
    store.upsert(dotted)
    assert store.load().entries["gpt-6.2-sol"] == dotted


def test_load_nika_config_merges_model_catalog_overlay(tmp_path: Path) -> None:
    """load_nika_config 合并 model_catalog.toml：新增、删除墓碑、默认继承。"""
    from nika.config import load_nika_config
    from nika.model_catalog import CatalogEntry, ModelCatalogStore
    from nika.models.models import configured_model_alias

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        "[providers.free_tokens]\n"
        'protocol = "openai"\n'
        'base_url = "https://gateway.example.com/v1"\n'
        'api_key_env = "NIKA_FREE_TOKENS_API_KEY"\n'
        "[models.fast]\n"
        'provider = "free_tokens"\n'
        'model_id = "kimi-k3.1-pro"\n'
        "[models.k28]\n"
        'provider = "free_tokens"\n'
        'model_id = "kimi-k2.8-highspeed"\n'
        "[specialists.main]\n"
        'model = "fast"\n'
        "[specialists.coder]\n"
        'model = "k28"\n',
        encoding="utf-8",
    )
    store = ModelCatalogStore(tmp_path / "model_catalog.toml")
    store.upsert(
        CatalogEntry(alias="k3", provider="free_tokens", model_id="kimi-k3")
    )
    store.set_default("k3")
    store.remove("k28")

    cfg = load_nika_config(cfg_path)
    assert set(cfg.models) == {"fast", "k3"}
    # main explicitly wrote model = "fast"; coder's k28 was tombstoned.
    assert cfg.specialists["main"].model == "fast"
    assert configured_model_alias(cfg, "main") == "fast"
    assert configured_model_alias(cfg, "coder") == "k3"
    assert configured_model_alias(cfg, "eval") == "k3"


async def test_routing_provider_live_model_crud_and_remote_fetch(
    tmp_path: Path,
) -> None:
    """免重启配模型：新增别名所有分身立即可见、拉网关模型、设默认、删除回退。"""
    from dataclasses import replace

    import httpx
    import pytest

    from nika.config import ModelEntry, ProviderEntry, load_nika_config
    from nika.model_catalog import ModelCatalogStore
    from nika.model_routes import ModelRouteStore
    from nika.models.models import RoutingModelProvider

    cfg = replace(
        load_nika_config(tmp_path / "absent.toml"),
        providers={
            "free_tokens": ProviderEntry(
                name="free_tokens",
                protocol="openai",
                base_url="https://gateway.example.com/v1",
                api_key_env="KTH_KEY",
            )
        },
        models={
            "fast": ModelEntry(
                alias="fast", provider="free_tokens", model_id="kimi-k3.1-pro"
            )
        },
    )
    seen_ids: list[str] = []

    def _factory(
        p: ProviderEntry, m: ModelEntry, key: str
    ) -> StaticModelProvider:
        del p, key
        seen_ids.append(m.model_id)
        return StaticModelProvider(m.model_id)

    async def _remote(p: ProviderEntry, key: str) -> list[str]:
        assert p.name == "free_tokens" and key == "secret"
        return ["kimi-k3", "coding-model-1201", "kimi-k3"]

    catalog = ModelCatalogStore(tmp_path / "model_catalog.toml")
    routes = ModelRouteStore(tmp_path / "model_routes.toml")
    main = RoutingModelProvider.from_config(
        cfg,
        {"KTH_KEY": "secret"},
        factory=_factory,
        remote_fetcher=_remote,
        route_store=routes,
        catalog_store=catalog,
    )
    coder = main.for_specialist("coder")

    remote = await main.fetch_remote_models()
    assert remote == ["coding-model-1201", "kimi-k3"]

    info = await main.upsert_model(
        "k3", model_id="kimi-k3", vision=True, fallback="fast"
    )
    assert info["model"] == "k3"
    assert "kimi-k3" in seen_ids
    assert {m["alias"] for m in coder.describe_models()["available"]} == {
        "fast",
        "k3",
    }
    assert catalog.load().entries["k3"].vision is True

    main.set_default_model("k3")
    assert main.current_alias() == "k3"
    assert coder.current_alias() == "k3"
    assert main.model_id == "kimi-k3"

    coder.switch_model("k3")
    await main.remove_model("k3")
    assert "k3" not in main.describe_models()["available"]
    assert routes.get("coder") == ""
    assert coder.current_alias() == "fast"
    with pytest.raises(ValueError, match="last usable"):
        await main.remove_model("fast")

    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200, json={"data": [{"id": "gpt-6.2-sol"}, {"id": "grok-4.7"}]}
        )
    )
    from nika.models.models import _default_remote_fetcher

    listed = await _default_remote_fetcher(
        cfg.providers["free_tokens"],
        "secret",
        client_factory=lambda **kw: httpx.AsyncClient(
            transport=transport, **kw
        ),
    )
    assert listed == ["gpt-6.2-sol", "grok-4.7"]


async def test_http_model_catalog_crud_api(tmp_path: Path) -> None:
    """Web /api/models 支持目录查询、拉网关列表、新增、设默认、删除且不泄密。"""
    from dataclasses import replace

    import httpx

    from nika.config import (
        ModelEntry,
        ProviderEntry,
        load_nika_config,
    )
    from nika.model_catalog import ModelCatalogStore
    from nika.model_routes import ModelRouteStore
    from nika.models.models import RoutingModelProvider
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app

    cfg = replace(
        load_nika_config(tmp_path / "absent.toml"),
        providers={
            "free_tokens": ProviderEntry(
                name="free_tokens",
                protocol="openai",
                base_url="https://gateway.example.com/v1",
                api_key_env="KTH_KEY",
            )
        },
        models={
            "fast": ModelEntry(
                alias="fast", provider="free_tokens", model_id="kimi-k3.1-pro"
            )
        },
    )

    async def _remote(p: ProviderEntry, key: str) -> list[str]:
        del p, key
        return ["deepseek-v4.1-flash", "kimi-k3"]

    router = RoutingModelProvider.from_config(
        cfg,
        {"KTH_KEY": "top-secret-token"},
        factory=lambda p, m, k: StaticModelProvider(m.model_id),
        remote_fetcher=_remote,
        route_store=ModelRouteStore(tmp_path / "routes.toml"),
        catalog_store=ModelCatalogStore(tmp_path / "catalog.toml"),
    )
    auth = SingleUserAuth.from_plaintext("739104")
    tx = RecordedFeishuTransport()
    storage = build_ledger_store(tmp_path / "h.db")
    deps = make_scheduler_deps(
        storage, router, NikaToolRuntime(), feishu_transport=tx
    )
    sched = NikaScheduler(deps)
    adapter = FeishuAdapter(
        scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
    )
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=adapter,
            auth=auth,
            scheduler=sched,
            model_router=lambda: router,
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            anon = await client.get("/api/models")
            assert anon.status_code == 401

            tok = auth.login("127.0.0.1", "739104").token
            client.cookies.set("nika_session", tok)
            r_list = await client.get("/api/models")
            assert r_list.status_code == 200
            assert "top-secret-token" not in r_list.text
            assert r_list.json()["providers"][0]["has_api_key"] is True

            r_remote = await client.get("/api/models/remote")
            assert r_remote.status_code == 200
            assert "kimi-k3" in r_remote.json()["models"]

            r_put = await client.put(
                "/api/models/ds",
                json={"model_id": "deepseek-v4.1-flash", "fallback": "fast"},
            )
            assert r_put.status_code == 200 and r_put.json()["ok"] is True
            assert router.catalog_info()["models"][-1]["alias"] == "ds"

            r_def = await client.post(
                "/api/models/default", json={"alias": "ds"}
            )
            assert r_def.status_code == 200 and r_def.json()["default"] == "ds"

            r_del = await client.delete("/api/models/ds")
            assert r_del.status_code == 200
            aliases = {m["alias"] for m in r_del.json()["models"]}
            assert aliases == {"fast"}
    finally:
        await sched.close()
        await storage.close()


async def test_feishu_model_config_subcommands(tmp_path: Path) -> None:
    """飞书 /model add|remote|default|del 免重启管理模型。"""
    from dataclasses import replace

    from nika.config import (
        ModelEntry,
        ProviderEntry,
        load_nika_config,
    )
    from nika.model_catalog import ModelCatalogStore
    from nika.model_routes import ModelRouteStore
    from nika.models.models import RoutingModelProvider
    from nika.runtime.feishu_commands import HELP_TEXT

    cfg = replace(
        load_nika_config(tmp_path / "absent.toml"),
        providers={
            "free_tokens": ProviderEntry(
                name="free_tokens",
                protocol="openai",
                base_url="https://gateway.example.com/v1",
                api_key_env="KTH_KEY",
            )
        },
        models={
            "fast": ModelEntry(
                alias="fast", provider="free_tokens", model_id="kimi-k3.1-pro"
            )
        },
    )

    async def _remote(p: ProviderEntry, key: str) -> list[str]:
        del p, key
        return ["gpt-6.2-sol", "kimi-k3"]

    router = RoutingModelProvider.from_config(
        cfg,
        {"KTH_KEY": "secret"},
        factory=lambda p, m, k: StaticModelProvider(m.model_id),
        remote_fetcher=_remote,
        route_store=ModelRouteStore(tmp_path / "routes.toml"),
        catalog_store=ModelCatalogStore(tmp_path / "catalog.toml"),
    )
    storage = build_ledger_store(tmp_path / "f.db")
    tx = RecordedFeishuTransport()
    deps = make_scheduler_deps(
        storage, router, NikaToolRuntime(), feishu_transport=tx
    )
    sched = NikaScheduler(deps)
    adapter = FeishuAdapter(
        scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
    )
    try:
        assert "/model add" in HELP_TEXT
        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_r",
                actor_id="ou_owner",
                chat_id="oc_m",
                text="/model remote",
            )
        )
        assert any("gpt-6.2-sol" in t for _, _, t in tx.created_cards)

        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_a",
                actor_id="ou_owner",
                chat_id="oc_m",
                text="/model add k3 kimi-k3 vision",
            )
        )
        assert router.catalog_info()["models"][-1]["vision"] is True
        assert router.current_alias() == "k3"

        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_d",
                actor_id="ou_owner",
                chat_id="oc_m",
                text="/model default k3",
            )
        )
        assert router.catalog_info()["default"] == "k3"

        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_x",
                actor_id="ou_owner",
                chat_id="oc_m",
                text="/model del k3",
            )
        )
        aliases = {m["alias"] for m in router.catalog_info()["models"]}
        assert aliases == {"fast"}
    finally:
        await sched.close()
        await storage.close()


def test_im_settings_store_and_config_overlay(tmp_path: Path) -> None:
    """IM 设置原子落盘（0600）、校验连接模式，并覆盖到 load_nika_config。"""
    import os

    import pytest

    from nika.config import load_nika_config
    from nika.im_settings import ImSettings, ImSettingsStore

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        "[feishu]\n"
        'credentials_source = "lark_cli"\n'
        'ws_transport = "lark_cli_event"\n',
        encoding="utf-8",
    )
    store = ImSettingsStore(tmp_path / "im_settings.toml")
    default = store.load()
    assert default.enabled is True and default.burst_window_ms == 800

    store.save(
        ImSettings(
            enabled=True,
            ws_transport="lark_oapi",
            owner_open_id="ou_owner",
            allowlist=("ou_owner", "ou_peer"),
            burst_window_ms=600,
        )
    )
    store.set_home("feishu:dm:oc_1", "oc_1")
    assert (os.stat(tmp_path / "im_settings.toml").st_mode & 0o777) == 0o600

    loaded = store.load()
    assert loaded.ws_transport == "lark_oapi"
    assert loaded.allowlist == ("ou_owner", "ou_peer")
    assert loaded.home_channel_id == "oc_1"

    cfg = load_nika_config(cfg_path)
    assert cfg.feishu.ws_transport == "lark_oapi"
    assert cfg.feishu.owner_open_id == "ou_owner"
    assert cfg.feishu.allowlist == ("ou_owner", "ou_peer")
    assert cfg.feishu.burst_window_ms == 600

    store.save(ImSettings(enabled=False))
    assert load_nika_config(cfg_path).feishu.credentials_source == "none"

    store.clear_home()
    assert store.load().home_channel_id == ""
    with pytest.raises(ValueError, match="ws_transport"):
        store.save(ImSettings(ws_transport="bogus"))


def test_im_diagnostics_gives_actionable_console_hints() -> None:
    """自检明确区分消息事件与卡片回调缺失，给出飞书后台点击路径并脱敏。"""
    from nika.im.im_health import build_im_diagnostics

    report = build_im_diagnostics(
        enabled=True,
        ws_transport="lark_cli_event",
        owner_open_id="ou_owner",
        app_id="cli_abcd12345678",
        has_app_secret=True,
        lark_cli_installed=True,
        bridge_connected=True,
        card_actions_ready=False,
    )
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["credentials"]["ok"] is True
    assert "cli_abcd12345678" not in str(report)
    assert by_id["message_event"]["ok"] is True
    assert by_id["card_callback"]["ok"] is False
    hint = by_id["card_callback"]["hint"]
    assert "回调配置" in hint and "card.action.trigger" in hint
    assert "发布" in hint


async def test_http_im_settings_api_and_hot_reconnect(tmp_path: Path) -> None:
    """Web /api/im/status 与 /api/im/config 保存后触发热重连且无需重启。"""
    import httpx

    from nika.im_settings import ImSettingsStore
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app

    store = ImSettingsStore(tmp_path / "im_settings.toml")
    reconnects: list[dict[str, Any]] = []

    async def _reconnect() -> dict[str, Any]:
        s = store.load()
        reconnects.append({"enabled": s.enabled, "mode": s.ws_transport})
        return {"connected": s.enabled, "card_actions_ready": False}

    auth = SingleUserAuth.from_plaintext("739104")
    tx = RecordedFeishuTransport()
    storage = build_ledger_store(tmp_path / "im.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider("ok"), NikaToolRuntime()
        )
    )
    adapter = FeishuAdapter(
        scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
    )
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=adapter,
            auth=auth,
            im_settings_store=store,
            im_reconnect=_reconnect,
            im_bridge_status=lambda: {
                "connected": True,
                "card_actions_ready": False,
                "mode": store.load().ws_transport or "lark_cli_event",
            },
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/api/im/status")).status_code == 401
            tok = auth.login("127.0.0.1", "739104").token
            client.cookies.set("nika_session", tok)

            r = await client.get("/api/im/status")
            assert r.status_code == 200 and r.json()["ok"] is True
            assert r.json()["bridge"]["connected"] is True

            r_put = await client.put(
                "/api/im/config",
                json={
                    "enabled": True,
                    "ws_transport": "lark_oapi",
                    "owner_open_id": "ou_owner",
                    "allowlist": ["ou_owner", "ou_helper"],
                    "burst_window_ms": 700,
                },
            )
            assert r_put.status_code == 200 and r_put.json()["ok"] is True
            assert reconnects == [{"enabled": True, "mode": "lark_oapi"}]

            await client.post(
                "/api/im/home",
                json={
                    "action": "set",
                    "thread_key": "feishu:dm:oc_9",
                    "channel_id": "oc_9",
                },
            )
            assert store.load().home_channel_id == "oc_9"
            await client.post("/api/im/home", json={"action": "clear"})
            assert store.load().home_channel_id == ""
    finally:
        await sched.close()
        await storage.close()


async def test_feishu_burst_batcher_merges_rapid_text_and_media() -> None:
    """飞书连发：0.8s 窗口内同会话多段文字/多图合并一轮；斜杠命令立即直通。"""
    from nika.contracts import AttachmentRef
    from nika.im.feishu_burst import FeishuBurstBatcher

    delivered: list[FeishuInboundEvent] = []

    async def _handler(ev: FeishuInboundEvent) -> None:
        delivered.append(ev)

    batcher = FeishuBurstBatcher(
        _handler, window_ms=60, max_messages=4, max_chars=200
    )
    att1 = AttachmentRef(
        attachment_id="a1",
        kind="image",
        filename="1.png",
        mime_type="image/png",
        size_bytes=10,
        local_path="/tmp/1.png",
    )
    att2 = AttachmentRef(
        attachment_id="a2",
        kind="image",
        filename="2.png",
        mime_type="image/png",
        size_bytes=10,
        local_path="/tmp/2.png",
    )
    try:
        await batcher.submit(
            FeishuInboundEvent(
                message_id="om_1",
                actor_id="ou_owner",
                chat_id="oc_1",
                text="看下这两张图",
                attachments=(att1,),
            )
        )
        await batcher.submit(
            FeishuInboundEvent(
                message_id="om_2",
                actor_id="ou_owner",
                chat_id="oc_1",
                text="第二张是报错",
                attachments=(att2,),
            )
        )
        await batcher.submit(
            FeishuInboundEvent(
                message_id="om_cmd",
                actor_id="ou_owner",
                chat_id="oc_1",
                text="/stop",
            )
        )
        assert len(delivered) == 2, "slash command flushes pending burst first"
        assert delivered[0].text == "看下这两张图\n第二张是报错"
        att_ids = [a.attachment_id for a in delivered[0].attachments]
        assert att_ids == ["a1", "a2"]
        assert delivered[1].text == "/stop"

        await batcher.submit(
            FeishuInboundEvent(
                message_id="om_3",
                actor_id="ou_owner",
                chat_id="oc_1",
                text="单独一条",
            )
        )
        await asyncio.sleep(0.12)
        assert [e.text for e in delivered] == [
            "看下这两张图\n第二张是报错",
            "/stop",
            "单独一条",
        ]
    finally:
        await batcher.close()


async def test_feishu_picker_cards_for_model_and_agent(tmp_path: Path) -> None:
    """飞书 /agent 与 /model 无参数时发可点击选择卡，点模型按钮直接切换。"""
    from nika.config import ModelEntry
    from nika.contracts import ControlActionKind
    from nika.im.feishu import build_cardkit2_payload
    from nika.im.feishu_live import parse_lark_card_action
    from nika.model_routes import ModelRouteStore
    from nika.models.models import RoutingModelProvider

    router = RoutingModelProvider(
        models={
            "fast": ModelEntry(
                alias="fast", provider="p", model_id="m-fast"
            ),
            "k28": ModelEntry(alias="k28", provider="p", model_id="m-k28"),
        },
        backends={
            "fast": StaticModelProvider("a"),
            "k28": StaticModelProvider("b"),
        },
        route_store=ModelRouteStore(tmp_path / "routes.toml"),
    )
    storage = build_ledger_store(tmp_path / "pick.db")
    tx = RecordedFeishuTransport()
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, router, NikaToolRuntime(), feishu_transport=tx
        )
    )
    adapter = FeishuAdapter(
        scheduler=sched, allowlist=frozenset({"ou_owner"}), transport=tx
    )
    try:
        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_ag",
                actor_id="ou_owner",
                chat_id="oc_m",
                text="/agent",
            )
        )
        agent_payload = build_cardkit2_payload(
            "pick", thread_key="feishu:dm:oc_m", agents=tx.last_agents
        )
        assert '"action": "switch"' in json.dumps(agent_payload)
        assert any(a[0] == "coder" for a in tx.last_agents)

        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_md",
                actor_id="ou_owner",
                chat_id="oc_m",
                text="/model",
            )
        )
        model_payload = build_cardkit2_payload(
            "pick",
            thread_key="feishu:dm:oc_m",
            model_choices=tx.last_model_choices,
        )
        dumped = json.dumps(model_payload)
        assert '"action": "switch_model"' in dumped
        assert '"target": "k28"' in dumped

        action = parse_lark_card_action(
            {
                "event": {
                    "operator": {"open_id": "ou_owner"},
                    "action": {
                        "value": {
                            "action": "switch_model",
                            "thread_key": "feishu:dm:oc_m",
                            "target": "k28",
                            "specialist": "main",
                        }
                    },
                }
            }
        )
        assert action is not None
        assert action.action == ControlActionKind.SWITCH_MODEL
        res = await sched.apply_control(action)
        assert res["ok"] is True
        assert router.current_alias() == "k28"
    finally:
        await sched.close()
        await storage.close()


async def test_feishu_set_home_binds_and_routes_schedules(
    tmp_path: Path,
) -> None:
    """飞书 /set-home 绑定默认投递会话，定时任务动态路由到该会话，可解绑。"""
    from nika.im_settings import ImSettingsStore
    from nika.watch.schedules import ScheduleRunner

    store = ImSettingsStore(tmp_path / "im_settings.toml")
    storage = build_ledger_store(tmp_path / "home.db")
    tx = RecordedFeishuTransport()
    sched = NikaScheduler(
        make_scheduler_deps(
            storage,
            StaticModelProvider("ok"),
            NikaToolRuntime(),
            feishu_transport=tx,
        )
    )
    adapter = FeishuAdapter(
        scheduler=sched,
        allowlist=frozenset({"ou_owner"}),
        transport=tx,
        im_settings_store=store,
    )
    try:
        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_h1",
                actor_id="ou_owner",
                chat_id="oc_home",
                text="/set-home",
            )
        )
        assert store.load().home_channel_id == "oc_home"
        assert any("🏠" in t for _, _, t in tx.created_cards)

        runner = ScheduleRunner(
            storage.ledger,
            sched.ingest,
            home_channel_resolver=lambda: store.load().home_channel_id,
        )
        from nika.storage.ledger_records import ScheduleRecord

        rec = ScheduleRecord(
            schedule_id="sch_1",
            prompt="ping",
            kind="cron",
            expr="0 9 * * *",
            next_run_at="2026-12-05T01:00:00Z",
            target_source="feishu",
            enabled=True,
            last_run_at=None,
            created_at="2026-12-04T00:00:00Z",
        )
        target = runner._reply_target_for(rec)
        assert target.channel_id == "oc_home"

        await adapter.handle_event(
            FeishuInboundEvent(
                message_id="om_h2",
                actor_id="ou_owner",
                chat_id="oc_home",
                text="/set-home off",
            )
        )
        assert store.load().home_channel_id == ""
        assert runner._reply_target_for(rec).channel_id == ""
    finally:
        await sched.close()
        await storage.close()


def test_select_feishu_transport_reads_env_credentials(tmp_path: Path) -> None:
    """K8s/无 macOS Keychain 场景：支持 NIKA_FEISHU_APP_ID/SECRET 环境变量直读。"""
    from dataclasses import replace

    from nika.config import load_nika_config
    from nika.daemon.assembly import _feishu_allowlist, _select_feishu_transport
    from nika.im.feishu import LarkApiFeishuTransport

    base = load_nika_config(tmp_path / "absent.toml")
    cfg = replace(
        base,
        feishu=replace(
            base.feishu,
            credentials_source="lark_cli",
            lark_cli_config=tmp_path / "missing-lark-config.json",
            ws_transport="lark_oapi",
            owner_open_id="ou_owner",
        ),
    )
    env = {
        "NIKA_FEISHU_APP_ID": "cli_env_test_123",
        "NIKA_FEISHU_APP_SECRET": "env-secret-value",
    }
    tx, creds = _select_feishu_transport(cfg, env)
    assert isinstance(tx, LarkApiFeishuTransport)
    assert creds is not None
    assert creds.app_id == "cli_env_test_123"
    assert creds.app_secret == "env-secret-value"
    assert _feishu_allowlist(cfg, creds, env) == frozenset({"ou_owner"})


def test_builtin_packs_have_no_max_steps_and_default_970k_context() -> None:
    from tests.support import load_integration_packs

    packs = load_integration_packs(NikaToolRuntime())
    assert len(packs) == 6
    for key, pack in packs.items():
        assert pack.hidden == (str(key) == "wish")
        assert pack.loop_config.max_steps is None
        assert pack.loop_config.context_window == 970_000


async def test_control_switch_state_sync_does_not_bind_foreign_task(
    tmp_path: Path,
) -> None:
    from nextloop import CandidateRequest

    from nika.contracts import SpecialistId
    from tests.support import make_minimal_packs

    bundle = build_ledger_store(tmp_path / "switch_iso.db")
    started = asyncio.Event()
    release = asyncio.Event()

    class _HoldingProvider:
        async def complete(
            self,
            _request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            started.set()
            await release.wait()
            return ModelResponse(
                content="done", finish_reason=FinishReason.STOP
            )

    sched = NikaScheduler(
        make_scheduler_deps(
            bundle,
            _HoldingProvider(),
            NikaToolRuntime(),
            packs=make_minimal_packs(SpecialistId.MAIN, SpecialistId.EVAL),
        )
    )
    try:
        task_id = await sched.ingest(
            IngressEnvelope(
                event_id="web:sw_iso_1",
                source="web",
                thread_key="web:sw_iso",
                prompt="hello main",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key="web:sw_iso",
                source="web",
                actor_id="web_owner",
                target="eval",
            )
        )
        assert res["ok"] is True
        evs = await bundle.ledger.list_output_events("web:sw_iso", limit=100)
        switched = [
            e
            for e in evs
            if e.kind == "state_sync" and e.payload.get("state") == "switched"
        ]
        assert switched
        last = switched[-1]
        assert last.specialist == "eval"
        assert last.task_id == ""
        assert last.session_id == ""
        assert last.task_id != task_id
    finally:
        release.set()
        await sched.close()
        bundle.store.close()
        await bundle.ledger.close()


async def test_model_context_window_roundtrip_and_loop_config_passthrough(
    tmp_path: Path,
) -> None:
    from nika.config import ModelEntry, ProviderEntry
    from nika.contracts import SpecialistId
    from nika.model_catalog import (
        CatalogEntry,
        ModelCatalogStore,
        validate_catalog_entry,
    )
    from nika.models.models import RoutingModelProvider
    from tests.support import load_integration_packs, make_scheduler_deps

    store = ModelCatalogStore(tmp_path / "model_catalog.toml")
    default_entry = validate_catalog_entry(
        CatalogEntry(alias="std", provider="free_tokens", model_id="m-std")
    )
    assert default_entry.context_window == 970_000
    big_entry = store.upsert(
        CatalogEntry(
            alias="big",
            provider="free_tokens",
            model_id="m-big",
            context_window=512_000,
        )
    )
    assert store.load().entries["big"] == big_entry

    providers = {
        "free_tokens": ProviderEntry(
            name="free_tokens",
            protocol="openai",
            base_url="https://gateway.example.com/v1",
            api_key_env="GW_KEY",
        )
    }
    models = {
        "fast": ModelEntry(
            alias="fast", provider="free_tokens", model_id="m-std"
        )
    }
    router = RoutingModelProvider(
        models=models,
        backends={},
        providers=providers,
        env={"GW_KEY": "test-key"},
        catalog_store=store,
    )
    assert router.describe_models()["context_window"] == 970_000
    await router.upsert_model(
        "big",
        model_id="m-big",
        provider="free_tokens",
        context_window=512_000,
    )
    catalog_models = {
        m["alias"]: m for m in router.catalog_info()["models"]
    }
    assert catalog_models["big"]["context_window"] == 512_000

    child = router.for_specialist("main", "big")
    assert child.describe_models()["context_window"] == 512_000

    bundle = build_ledger_store(tmp_path / "ctx_pass.db")
    runtime = NikaToolRuntime()
    packs = load_integration_packs(runtime)
    deps = make_scheduler_deps(bundle, router, runtime, packs=packs)
    sched = NikaScheduler(deps)
    try:
        sched.set_provider_resolver(lambda _role: child)
        decision = await bundle.ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:ctx_1",
                source="web",
                thread_key="web:ctx",
                prompt="hi",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        task = decision.task
        assert task is not None
        pack = packs[SpecialistId.MAIN]
        _tools, loop_cfg = sched._assemble_runtime_and_config(task, pack)
        assert loop_cfg.max_steps is None
        assert loop_cfg.context_window == 512_000
    finally:
        await sched.close()
        bundle.store.close()
        await bundle.ledger.close()


async def test_dreaming_digests_memory_without_archiving_idle_threads(
    tmp_path: Path,
) -> None:
    from nextloop import EventType, NewEvent, SurfaceOp

    from nika.daemon.dreaming import DreamingEngine, DreamingProposal

    bundle = build_ledger_store(tmp_path / "dream_keep.db")
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    try:
        dec = await bundle.ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:dream_keep_1",
                source="web",
                thread_key="web:dream_keep",
                prompt="remember this",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        epoch, seq, _ = await bundle.store.attach_writer(sid, force=True)
        await bundle.store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    0,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {"role": "user", "content": "remember"}
                    },
                )
            ],
        )
        await bundle.ledger.settle_delivered(dec.task.task_id, "fm1", "ok")

        async def _analyzer(_text: str) -> DreamingProposal:
            return DreamingProposal(facts=("user likes clean history",))

        engine = DreamingEngine(
            ledger=bundle.ledger,
            store=bundle.store,
            memory_dir=mem_dir,
            analyzer=_analyzer,
        )
        result = await engine.run_once()
        assert result.digested_threads == ("web:dream_keep",)
        th = await bundle.ledger.get_thread("web:dream_keep")
        assert th is not None
        assert th.dreamed_at is not None
        assert th.archived_at is None
        visible = await bundle.ledger.list_threads()
        assert "web:dream_keep" in {t.thread_key for t in visible}
    finally:
        bundle.store.close()
        await bundle.ledger.close()


async def test_unarchive_control_restores_thread_to_default_list(
    tmp_path: Path,
) -> None:
    from tests.support import make_minimal_packs

    bundle = build_ledger_store(tmp_path / "unarchive.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            bundle,
            StaticModelProvider("ok"),
            NikaToolRuntime(),
            packs=make_minimal_packs(),
        )
    )
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="web:unarch_1",
                source="web",
                thread_key="web:unarch",
                prompt="hello",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.gather(*sched.active_tasks)
        arch = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.ARCHIVE,
                thread_key="web:unarch",
                source="web",
                actor_id="web_owner",
            )
        )
        assert arch["ok"] is True
        assert await bundle.ledger.list_threads() == ()
        unarch = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.UNARCHIVE,
                thread_key="web:unarch",
                source="web",
                actor_id="web_owner",
            )
        )
        assert unarch["ok"] is True
        restored = await bundle.ledger.list_threads()
        assert [t.thread_key for t in restored] == ["web:unarch"]
    finally:
        await sched.close()
        bundle.store.close()
        await bundle.ledger.close()


async def test_consult_and_ingress_emit_live_prompt_and_report_events(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from nextloop import ToolCall

    from nika.contracts import SpecialistId, TaskKind
    from nika.web.http_client_api import _visible_turn_dicts
    from tests.support import ScriptedModelProvider, make_minimal_packs

    bundle = build_ledger_store(tmp_path / "consult_feed.db")
    provider = ScriptedModelProvider(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "call_1",
                        "consult_peer",
                        json.dumps(
                            {
                                "specialist": "eval",
                                "question": "Find readability issues",
                                "artifact": "X" * 5000,
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "rep_1",
                        "report_task",
                        json.dumps(
                            {
                                "status": "done",
                                "summary": "盲审结论：结构需精简",
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            "汇总完毕",
        ]
    )
    deps = make_scheduler_deps(
        bundle,
        provider,
        NikaToolRuntime(),
        packs=make_minimal_packs(SpecialistId.MAIN, SpecialistId.EVAL),
    )
    sched = NikaScheduler(
        replace(
            deps,
            specialist_tools={
                "main": frozenset({"consult_peer"}),
                "eval": frozenset({"report_task"}),
            },
        )
    )
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="web:consult_feed_1",
                source="web",
                thread_key="web:consult_feed",
                prompt="帮我看看这篇",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        evs = await bundle.ledger.list_output_events(
            "web:consult_feed", limit=500
        )
        started = [e for e in evs if e.kind == "task_started"]
        assert any(
            e.specialist == "main"
            and e.payload.get("prompt") == "帮我看看这篇"
            for e in started
        )
        consult_started = [
            e
            for e in started
            if e.specialist == "eval" and e.payload.get("kind") == "consult"
        ]
        assert len(consult_started) == 1
        preview = str(consult_started[0].payload.get("prompt") or "")
        assert "Find readability issues" in preview
        assert len(preview) <= 1000

        reports = [
            e
            for e in evs
            if e.specialist == "eval" and e.kind == "agent_report"
        ]
        assert len(reports) == 1
        assert "盲审结论：结构需精简" in str(reports[0].payload.get("text"))
        assert reports[0].task_id == consult_started[0].task_id

        tasks = await bundle.ledger.list_tasks_for_thread("web:consult_feed")
        wire_turns = _visible_turn_dicts(tasks, evs, after=0)
        consult_turns = [
            t for t in wire_turns if t.get("kind") == TaskKind.CONSULT.value
        ]
        assert len(consult_turns) == 1
        assert "Find readability issues" in consult_turns[0]["prompt"]
        assert len(consult_turns[0]["prompt"]) <= 1000
    finally:
        await sched.close()
        bundle.store.close()
        await bundle.ledger.close()


async def test_dispatch_emits_task_started_with_goal(tmp_path: Path) -> None:
    from dataclasses import replace

    from nextloop import ToolCall

    from nika.contracts import SpecialistId
    from tests.support import ScriptedModelProvider, make_minimal_packs

    bundle = build_ledger_store(tmp_path / "dispatch_feed.db")
    provider = ScriptedModelProvider(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "d_1",
                        "message_peer",
                        json.dumps(
                            {
                                "specialist": "eval",
                                "message": "Review the API contract",
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "r_1",
                        "report_task",
                        json.dumps(
                            {"status": "done", "summary": "API looks good"}
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            "done",
        ]
    )
    deps = make_scheduler_deps(
        bundle,
        provider,
        NikaToolRuntime(),
        packs=make_minimal_packs(SpecialistId.MAIN, SpecialistId.EVAL),
    )
    sched = NikaScheduler(
        replace(
            deps,
            specialist_tools={
                "main": frozenset({"message_peer"}),
                "eval": frozenset({"report_task"}),
            },
        )
    )
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="web:disp_feed_1",
                source="web",
                thread_key="web:disp_feed",
                prompt="check api",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        evs = await bundle.ledger.list_output_events("web:disp_feed", limit=500)
        child_started = [
            e
            for e in evs
            if e.kind == "task_started" and e.specialist == "eval"
        ]
        assert len(child_started) == 1
        assert child_started[0].payload["kind"] == "dispatch"
        assert child_started[0].payload["prompt"] == "Review the API contract"
    finally:
        await sched.close()
        bundle.store.close()
        await bundle.ledger.close()


async def test_thread_custom_title_persists_and_auto_title_truncates_to_20(
    tmp_path: Path,
) -> None:
    import pytest

    from nika.storage.db import NikaLedger
    from nika.storage.ledger_records import (
        THREAD_TITLE_MAX,
        display_thread_title,
    )

    db_path = tmp_path / "titles.db"
    ledger = NikaLedger(db_path)
    long_prompt = "你的wiki是热加载的吗？里面有没有配置git手段？我们一起来看看"
    quoted_prompt = "[Quoted Message]\nNone\n\n帮我检查一下发布流水线的配置"
    try:
        await ledger.accept_ingress(
            IngressEnvelope(
                event_id="e_long",
                source="web",
                thread_key="web:long",
                prompt=long_prompt,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await ledger.accept_ingress(
            IngressEnvelope(
                event_id="e_quoted",
                source="feishu",
                thread_key="feishu:thread:q",
                prompt=quoted_prompt,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert THREAD_TITLE_MAX == 20
        titles = await ledger.first_prompts_for_threads(
            ["web:long", "feishu:thread:q"]
        )
        assert len(titles["web:long"]) <= 20
        assert titles["web:long"].endswith("…")
        assert titles["feishu:thread:q"].startswith("帮我检查一下发布")
        assert len(titles["feishu:thread:q"]) <= 20

        assert await ledger.set_thread_title("web:long", "  架构评审  ") is True
        th = await ledger.get_thread("web:long")
        assert th is not None
        assert th.custom_title == "架构评审"
        assert display_thread_title(th, titles["web:long"]) == "架构评审"
        with pytest.raises(ValueError, match="20"):
            await ledger.set_thread_title("web:long", "超" * 21)
    finally:
        await ledger.close()

    reopened = NikaLedger(db_path)
    try:
        th = await reopened.get_thread("web:long")
        assert th is not None
        assert th.custom_title == "架构评审"
    finally:
        await reopened.close()


async def test_session_ctl_find_inspect_and_rename_by_title(
    tmp_path: Path,
) -> None:
    bundle = build_ledger_store(tmp_path / "session_names.db")
    runtime = NikaToolRuntime()
    from nika.runtime.sessions import register_session_tools

    register_session_tools(runtime, bundle.store, bundle.ledger)
    try:
        dec = await bundle.ledger.accept_ingress(
            IngressEnvelope(
                event_id="e_named",
                source="web",
                thread_key="web:named",
                prompt="先随便说点什么",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        epoch, seq, _ = await bundle.store.attach_writer(sid, force=True)
        from nextloop import EventType, NewEvent, SurfaceOp

        await bundle.store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    0,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {"role": "user", "content": "发布 checklist"}
                    },
                ),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": {
                            "role": "assistant",
                            "content": "checklist 已核对完毕",
                        }
                    },
                ),
            ],
        )
        await bundle.ledger.set_thread_title("web:named", "发布复盘")

        found = await runtime.invoke_direct(
            "session_ctl", {"action": "find", "query": "发布"}
        )
        assert "发布复盘" in found.content
        assert "web:named" in found.content
        assert sid in found.content

        inspected = await runtime.invoke_direct(
            "session_ctl", {"action": "inspect", "title": "发布复盘"}
        )
        assert "checklist 已核对完毕" in inspected.content

        renamed = await runtime.invoke_direct(
            "session_ctl",
            {
                "action": "rename",
                "target_title": "发布复盘",
                "title": "上线复盘",
            },
        )
        assert "上线复盘" in renamed.content
        th = await bundle.ledger.get_thread("web:named")
        assert th is not None and th.custom_title == "上线复盘"

        recent = await runtime.invoke_direct(
            "session_ctl", {"action": "recent"}
        )
        assert "上线复盘" in recent.content
    finally:
        bundle.store.close()
        await bundle.ledger.close()


async def test_feishu_rename_slash_command(tmp_path: Path) -> None:
    from nika.runtime.feishu_commands import handle_feishu_slash_command
    from tests.support import make_minimal_packs

    bundle = build_ledger_store(tmp_path / "feishu_rename.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            bundle,
            StaticModelProvider("ok"),
            NikaToolRuntime(),
            packs=make_minimal_packs(),
        )
    )
    try:
        await bundle.ledger.ensure_thread("feishu:dm:oc_r", "feishu_dm")
        reply = await handle_feishu_slash_command(
            "/rename 飞书改名",
            thread_key="feishu:dm:oc_r",
            actor_id="ou_owner",
            scheduler=sched,
            ledger=bundle.ledger,
        )
        assert reply is not None and "飞书改名" in reply
        th = await bundle.ledger.get_thread("feishu:dm:oc_r")
        assert th is not None and th.custom_title == "飞书改名"
        empty = await handle_feishu_slash_command(
            "/rename",
            thread_key="feishu:dm:oc_r",
            actor_id="ou_owner",
            scheduler=sched,
            ledger=bundle.ledger,
        )
        assert empty is not None and "飞书改名" in empty
    finally:
        await sched.close()
        bundle.store.close()
        await bundle.ledger.close()


def test_cardkit2_payload_avoids_v1_action_containers() -> None:
    """Card 2.0 rejects `"tag": "action"` (Feishu 230099); use column_set."""
    from nika.im.feishu import build_cardkit2_payload

    def _walk(node: Any) -> list[dict[str, Any]]:
        if isinstance(node, dict):
            return [node] + [
                item for v in node.values() for item in _walk(v)
            ]
        if isinstance(node, list):
            return [item for v in node for item in _walk(v)]
        return []

    switch_pair = ["switch", "switch"]
    expected_by_state = {
        CardState.RUNNING: [*switch_pair, "switch_model", "stop"],
        CardState.ERROR: [*switch_pair, "switch_model", "retry"],
        CardState.INTERRUPTED: [*switch_pair, "switch_model", "resume"],
        CardState.NEED_DECISION: [
            *switch_pair,
            "switch_model",
            "decide",
            "decide",
        ],
    }
    for state, expected_actions in expected_by_state.items():
        card = build_cardkit2_payload(
            "状态正文",
            steps=["✓ read src/nika/im/feishu.py"],
            thread_key="feishu:dm:oc_v2",
            state=state,
            approval_id="appr_1",
            agents=[("main", "running", True), ("coder", "idle", False)],
            model_choices=[("kimi-k3.1-pro", "kimi-k3.1-pro", True)],
        )
        assert card["schema"] == "2.0"
        nodes = _walk(card)
        assert not any(n.get("tag") == "action" for n in nodes)
        assert not any("actions" in n for n in nodes)
        assert any(n.get("tag") == "column_set" for n in nodes)

        seen: list[str] = []
        for btn in (n for n in nodes if n.get("tag") == "button"):
            if btn.get("form_action_type") == "submit":
                val = btn["value"]
            else:
                behavior = btn["behaviors"][0]
                assert behavior["type"] == "callback"
                val = behavior["value"]
                assert "value" not in btn
            seen.append(val["action"])
            parsed = parse_lark_card_action(
                {
                    "operator": {"open_id": "ou_owner"},
                    "action": {"value": val, "form_value": {}},
                }
            )
            assert isinstance(parsed, ControlAction)
        assert seen == expected_actions


async def test_feishu_card_streams_only_final_reply_not_step_narration() -> None:
    """Intermediate assistant deltas between tools must never hit Feishu."""
    from nextloop import PreviewKind

    from nika.im.feishu import PreviewProgressBridge

    now = [20.0]
    tx = RecordedFeishuTransport()
    card = LiveStatusCardSession(
        transport=tx,
        channel_id="oc_final_only",
        thread_key="feishu:dm:oc_final_only",
        clock=lambda: now[0],
    )
    bridge = PreviewProgressBridge(card, label="main")
    for step, narration, tool_name in (
        (1, "先看一下配置文件", "read"),
        (2, "准备修改调度器参数", "edit"),
    ):
        bridge.publish(
            _preview(
                PreviewKind.ATTEMPT_STARTED,
                step=step,
                delta={"mode": "provider_delta"},
            )
        )
        bridge.publish(
            _preview(
                PreviewKind.DELTA,
                step=step,
                delta={"channel": "content", "delta": narration},
            )
        )
        bridge.publish(
            _preview(
                PreviewKind.DELTA,
                step=step,
                delta={
                    "channel": "tool_call",
                    "index": 0,
                    "call_id": f"c_{step}",
                    "name_delta": tool_name,
                    "arguments_delta": '{"path":"src/nika/runtime/scheduler.py"}',
                },
            )
        )
        now[0] += 3.0
        await bridge.flush()

    await card.finalize("改完了，单测全绿。", state=CardState.FINAL)
    assert len(tx.created_cards) == 1
    all_card_texts = [t for *_, t in tx.created_cards + tx.patched_cards]
    assert all("先看一下配置文件" not in t for t in all_card_texts)
    assert all("准备修改调度器参数" not in t for t in all_card_texts)
    assert "改完了，单测全绿。" in tx.patched_cards[-1][-1]


async def test_real_card2_callback_envelope_e2e_decide_and_cli(
    tmp_path: Path,
) -> None:
    """Real Feishu card.action.trigger v2 + lark-cli envelopes reach scheduler."""
    from nika.contracts import ReportStatus, TaskStatus
    from nika.im.feishu import CardMeta, _encode_action_card
    from nika.im.feishu_live import _normalize_lark_cli_card_action

    tk = "feishu:dm:oc_card2_real"
    storage = build_ledger_store(tmp_path / "card2_cb.db")
    tx = RecordedFeishuTransport()
    sched = NikaScheduler(
        make_scheduler_deps(
            storage,
            StaticModelProvider("resumed after approval"),
            NikaToolRuntime(),
            feishu_transport=tx,
        )
    )
    handler = _make_card_action_handler(
        sched, frozenset({"ou_owner"}), "ou_owner"
    )
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_cb_1",
                source="feishu_dm",
                thread_key=tk,
                prompt="deploy?",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_card2_real"),
            )
        )
        assert dec.task is not None
        await storage.ledger.record_report(
            dec.task.task_id, ReportStatus.NEED_DECISION, "ok?"
        )
        await storage.ledger.set_task_status(
            dec.task.task_id, TaskStatus.NEED_DECISION
        )

        card_json = json.loads(
            _encode_action_card(
                "等你拍板",
                CardMeta(
                    thread_key=tk,
                    state=CardState.NEED_DECISION,
                    approval_id=dec.task.task_id,
                ),
            )
        )
        assert card_json["schema"] == "2.0"
        form = next(
            el for el in card_json["body"]["elements"] if el["tag"] == "form"
        )
        approve_btn = next(
            el
            for el in form["elements"]
            if el.get("tag") == "button"
            and el.get("value", {}).get("decision") == "approve"
        )

        envelope = {
            "schema": "2.0",
            "header": {
                "event_id": "evt_card2_approve_1",
                "event_type": "card.action.trigger",
                "create_time": "1734000000000",
                "token": "v_token",
                "app_id": "cli_app",
                "tenant_key": "tenant_1",
            },
            "event": {
                "operator": {
                    "union_id": "on_owner",
                    "user_id": "u_owner",
                    "open_id": "ou_owner",
                },
                "token": "c_token",
                "action": {
                    "tag": "button",
                    "name": approve_btn["name"],
                    "form_action_type": approve_btn["form_action_type"],
                    "value": approve_btn["value"],
                    "form_value": {"note": "先跑单测再推"},
                },
                "host": "im",
                "context": {
                    "open_message_id": "om_card2_real",
                    "open_chat_id": "oc_card2_real",
                },
            },
        }
        parsed = parse_lark_card_action(envelope)
        assert parsed is not None
        assert parsed.action == ControlActionKind.DECIDE
        assert parsed.decision == "approve"
        assert parsed.approval_id == dec.task.task_id
        assert parsed.text == "先跑单测再推"
        assert parsed.actor_id == "ou_owner"

        await handler(envelope)
        await sched.drain()
        settled = await storage.ledger.get_task(dec.task.task_id)
        assert settled is not None
        assert settled.status == TaskStatus.DONE

        # lark-cli NDJSON envelope for a stop button rendered in Card 2.0.
        run_card = json.loads(
            _encode_action_card(
                "执行中",
                CardMeta(thread_key=tk, state=CardState.RUNNING),
            )
        )
        stop_row = next(
            el
            for el in run_card["body"]["elements"]
            if el["tag"] == "column_set"
        )
        stop_btn = stop_row["columns"][0]["elements"][0]
        stop_val = stop_btn["behaviors"][0]["value"]
        cli_norm = _normalize_lark_cli_card_action(
            {
                "event_id": "evt_cli_stop_1",
                "operator_id": "ou_owner",
                "open_message_id": "om_card2_real",
                "open_chat_id": "oc_card2_real",
                "action_name": "",
                "action_value": json.dumps(stop_val, ensure_ascii=False),
                "form_value": "{}",
            }
        )
        assert cli_norm is not None
        cli_action = parse_lark_card_action(cli_norm)
        assert cli_action is not None
        assert cli_action.action == ControlActionKind.STOP
        assert cli_action.thread_key == tk
    finally:
        await sched.close()
        await storage.close()
