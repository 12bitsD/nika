"""Tests for specialist-orchestrated `/wish` mode."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from nextloop import (
    CandidateRequest,
    EventType,
    FinishReason,
    Message,
    ModelResponse,
    NewEvent,
    SurfaceOp,
    ToolCall,
)
from nextloop.events.codec import message_to_data
from support import (
    build_ledger_store,
    load_integration_packs,
    register_integration_tools,
)

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskStatus,
)
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.delivery import SchedulerDeps
from nika.events import OutputEventBus
from nika.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.feishu_commands import handle_feishu_slash_command
from nika.packs import load_specialist_packs
from nika.scheduler import (
    MESSAGE_PEER_SPEC,
    TEAM_CTL_SPEC,
    NikaScheduler,
    _parse_peer_message_request,
)
from nika.team_ops import _TEAM_SPECIALISTS
from nika.tools import NikaToolRuntime
from nika.wish_mode import (
    WISH_SPECIALIST,
    WISH_USAGE_TEXT,
    extract_wish_body,
    is_wish_prompt,
    render_context_snapshot,
    seed_wish_session,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_wish_prompt_detection_and_body() -> None:
    assert is_wish_prompt("/wish review a.py")
    assert is_wish_prompt("  /WISH\n放大一下这个方案  ")
    assert is_wish_prompt("/wish")
    assert not is_wish_prompt("/wishlist")
    assert not is_wish_prompt("/ws /tmp")
    assert not is_wish_prompt("help /wish me")
    assert extract_wish_body("/wish 深度 review a.py") == "深度 review a.py"
    assert extract_wish_body("/WISH\n第二行") == "第二行"
    assert extract_wish_body("/wish   ") == ""
    assert "/wish" in WISH_USAGE_TEXT


async def test_render_context_snapshot_strips_envelopes_and_tools() -> None:
    storage = build_ledger_store(Path(":memory:"))
    sid = "sess_src"
    epoch, seq, _ = await storage.store.attach_writer(sid)
    await storage.store.append(
        sid,
        epoch,
        seq + 1,
        [
            NewEvent(EventType.TURN_START, turn=1, step=0),
            NewEvent(
                EventType.COMPACTION,
                turn=1,
                step=1,
                surface_op=SurfaceOp.EPOCH,
                payload={"summary": "早前在修 auth.py 的重试锁"},
            ),
            NewEvent(
                EventType.USER_MESSAGE,
                turn=2,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(
                        Message(
                            role="user",
                            content=(
                                "[RuntimeContext: role=main | source=web]\n"
                                "[MessageContext]\nfrom: 牢大\n\n"
                                "[QueueReminder]\n排队提醒\n\n"
                                "接着看 src/demo.py 的超时重试"
                            ),
                        )
                    )
                },
            ),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                turn=2,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(
                        Message(
                            role="assistant",
                            content="",
                            tool_calls=(ToolCall("c1", "message_peer", "{}"),),
                        )
                    )
                },
            ),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                turn=2,
                step=2,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(
                        Message(
                            role="assistant",
                            content="超时参数在 src/demo.py 第 42 行",
                        )
                    )
                },
            ),
            NewEvent(EventType.TURN_END, turn=2, step=2),
        ],
    )
    snap = render_context_snapshot(await storage.store.load_surface(sid))
    assert "早前在修 auth.py 的重试锁" in snap
    assert "接着看 src/demo.py 的超时重试" in snap
    assert "第 42 行" in snap
    assert "[MessageContext]" not in snap
    assert "[RuntimeContext" not in snap
    assert "[QueueReminder]" not in snap
    assert "message_peer" not in snap
    huge = [
        NewEvent(
            EventType.USER_MESSAGE,
            turn=3,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": message_to_data(
                    Message(role="user", content="x" * 30_000)
                )
            },
        )
    ]
    assert len(render_context_snapshot(huge)) <= 20_100
    await storage.close()


async def test_seed_wish_session_writes_closed_turn_one_once() -> None:
    storage = build_ledger_store(Path(":memory:"))
    epoch, seq, _ = await storage.store.attach_writer("src_s")
    await storage.store.append(
        "src_s",
        epoch,
        seq + 1,
        [
            NewEvent(EventType.TURN_START, turn=1, step=0),
            NewEvent(
                EventType.USER_MESSAGE,
                turn=1,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(
                        Message(role="user", content="背景：优化导出速度")
                    )
                },
            ),
            NewEvent(EventType.TURN_END, turn=1, step=1),
        ],
    )
    ok = await seed_wish_session(
        storage.store, source_session_id="src_s", wish_session_id="wish_s"
    )
    assert ok is True
    again = await seed_wish_session(
        storage.store, source_session_id="src_s", wish_session_id="wish_s"
    )
    assert again is False
    events = await storage.store.load_recovery("wish_s")
    assert [e.event_type for e in events] == [
        EventType.TURN_START,
        EventType.USER_MESSAGE,
        EventType.ASSISTANT_MESSAGE,
        EventType.TURN_END,
    ]
    assert {e.turn for e in events} == {1}
    _, last_seq, last_turn = await storage.store.attach_writer("wish_s")
    assert last_seq == 4
    assert last_turn == 1
    await storage.close()


def test_hidden_wish_pack_and_picker_exclusion() -> None:
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[*ALL_DECLARED_TOOLS, "read_tool_result"],
        shared_skills_dir=REPO_ROOT / "skills",
    )
    wish = packs[WISH_SPECIALIST]
    assert wish.hidden is True
    assert wish.tools == frozenset({"read", "grep", "bash"})
    assert str(SpecialistId.MAIN) in packs
    assert not packs[SpecialistId.MAIN].hidden
    assert (
        WISH_SPECIALIST
        not in MESSAGE_PEER_SPEC.parameters["properties"]["specialist"]["enum"]
    )
    assert (
        WISH_SPECIALIST
        not in TEAM_CTL_SPEC.parameters["properties"]["specialist"]["enum"]
    )
    assert WISH_SPECIALIST not in _TEAM_SPECIALISTS
    with pytest.raises(ValueError):
        _parse_peer_message_request(
            {"specialist": WISH_SPECIALIST, "message": "hi"}
        )


async def test_feishu_picker_and_agent_switch_hide_wish(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "pickers.db")
    runtime = NikaToolRuntime()
    packs = load_integration_packs(runtime)
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=_WishFlowProvider(),
            runtime=runtime,
            packs=packs,  # type: ignore[arg-type]
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        await storage.ledger.ensure_thread("feishu:dm:c1", "feishu_dm")
        listing = await handle_feishu_slash_command(
            "/agent",
            thread_key="feishu:dm:c1",
            actor_id="ou_owner",
            scheduler=sched,
            packs=packs,
            ledger=storage.ledger,
        )
        assert listing is not None
        assert "`main`" in listing
        assert "`wish`" not in listing
        denied = await handle_feishu_slash_command(
            "/agent wish",
            thread_key="feishu:dm:c1",
            actor_id="ou_owner",
            scheduler=sched,
            packs=packs,
            ledger=storage.ledger,
        )
        assert denied is not None and "未知分身" in denied
        switched = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.SWITCH,
                thread_key="feishu:dm:c1",
                source="web",
                actor_id="ou_owner",
                target="wish",
            )
        )
        assert switched["ok"] is False
        adapter = FeishuAdapter(
            scheduler=sched,
            allowlist=frozenset({"ou_owner"}),
            transport=RecordedFeishuTransport(),
        )
        meta = adapter._agent_picker_meta(sched._deps, "feishu:dm:c1", "main")
        picker_roles = [a[0] for a in meta.agents]
        assert "main" in picker_roles
        assert "wish" not in picker_roles
    finally:
        await sched.close()
        await storage.close()


class _WishFlowProvider:
    """Scripted provider driving wish -> main -> coder/eval via message_peer."""

    def __init__(self) -> None:
        self.wish_requests: list[CandidateRequest] = []
        self.main_requests: list[CandidateRequest] = []
        self.peer_calls: list[str] = []
        self.hold_wish = False
        self.wish_running = 0
        self.both_wish_running = asyncio.Event()
        self.release_wish = asyncio.Event()

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        if "你是 `wish`" in sys_p:
            self.wish_requests.append(request)
            if self.hold_wish:
                self.wish_running += 1
                if self.wish_running >= 2:
                    self.both_wish_running.set()
                await self.release_wish.wait()
            has_tools = any(m.role == "tool" for m in request.messages)
            if not has_tools:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            f"w_read_{len(self.wish_requests)}",
                            "read",
                            json.dumps({"path": "src/demo.py"}),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            mission = (
                "目标：`src/demo.py`。找出 100 个风险项、100 个质量问题、"
                "100 个稳定性隐患，逐条给行号与 PoC。\n"
                '```json\n{"target_files": ["src/demo.py"], '
                '"workspace": "", "read_only": true, '
                '"fix_requested": false}\n```'
            )
            return ModelResponse(
                content=mission, finish_reason=FinishReason.STOP
            )
        if "你是 `coder`" in sys_p or "你是 `eval`" in sys_p:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"rep_{len(self.peer_calls)}_{request.step}",
                        "report_task",
                        json.dumps(
                            {"status": "done", "summary": "已核实无 P0"}
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        self.main_requests.append(request)
        is_wish_followup = any(
            "[wish 放大任务书]" in (m.content or "")
            for m in request.messages
            if m.role == "user"
        )
        if not is_wish_followup:
            return ModelResponse(
                content="背景已记录：关注 src/demo.py 的重试与导出",
                finish_reason=FinishReason.STOP,
            )
        if any(m.role == "tool" for m in request.messages):
            return ModelResponse(
                content="验真完成：0 个 P0，全部只读未改码。",
                finish_reason=FinishReason.STOP,
            )
        calls = []
        for idx, role in enumerate(("coder", "eval"), 1):
            self.peer_calls.append(role)
            calls.append(
                ToolCall(
                    f"mp_{idx}_{len(self.main_requests)}",
                    "message_peer",
                    json.dumps(
                        {"specialist": role, "message": "审计 src/demo.py"}
                    ),
                )
            )
        return ModelResponse(
            tool_calls=tuple(calls), finish_reason=FinishReason.TOOL_CALLS
        )


async def _wait_tasks(
    sched: NikaScheduler, task_ids: list[str], timeout_s: float = 5.0
) -> None:
    await asyncio.wait_for(
        asyncio.gather(*(sched._runs.wait_settled(tid) for tid in task_ids)),
        timeout=timeout_s,
    )


async def test_wish_inherits_context_streams_tools_and_hands_to_main(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "flow.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    ws_dir = tmp_path / "src"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "demo.py").write_text("def retry():\n    return 1\n")
    packs = load_integration_packs(runtime)
    provider = _WishFlowProvider()
    tx = RecordedFeishuTransport()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,  # type: ignore[arg-type]
            feishu_transport=tx,
            event_bus=OutputEventBus(storage.ledger),
        )
    )
    tk = "feishu:dm:wish_flow"
    target = ReplyTarget(ReplyKind.FEISHU_CARD, channel_id="oc_wish")
    try:
        t_main = await sched.ingest(
            IngressEnvelope(
                event_id="ev_ctx",
                source="feishu_dm",
                thread_key=tk,
                prompt="我们在改 src/demo.py 的重试逻辑",
                reply_target=target,
            )
        )
        await _wait_tasks(sched, [t_main])

        t_wish1 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_w1",
                source="feishu_dm",
                thread_key=tk,
                prompt="/wish 深度 review 一下这个文件",
                reply_target=target,
            )
        )
        await _wait_tasks(sched, [t_wish1])
        await asyncio.wait_for(sched.drain(), timeout=5)

        w1 = await storage.ledger.get_task(t_wish1)
        m1 = await storage.ledger.get_task(t_main)
        assert w1 is not None and m1 is not None
        assert str(w1.specialist) == WISH_SPECIALIST
        assert w1.session_id != m1.session_id
        thread = await storage.ledger.get_thread(tk)
        assert thread is not None
        assert thread.focus_specialist == SpecialistId.MAIN.value

        assert len(provider.wish_requests) == 2
        first_req = provider.wish_requests[0]
        assert first_req.turn == 2
        tool_names = {t.name for t in first_req.tools}
        assert {"read", "grep", "bash"} <= tool_names
        assert "write" not in tool_names and "edit" not in tool_names
        second_req = provider.wish_requests[1]
        joined = "\n".join(m.content or "" for m in second_req.messages)
        assert "[对话上下文快照" in joined
        assert "我们在改 src/demo.py 的重试逻辑" in joined

        followup = await storage.ledger.get_child_by_call_id(
            t_wish1, f"wish_mission_{t_wish1}"
        )
        assert followup is not None
        assert followup.specialist == SpecialistId.MAIN
        assert followup.session_id == m1.session_id
        assert followup.status == TaskStatus.DONE
        assert "[wish 放大任务书]" in followup.prompt
        assert "找出 100 个风险项" in followup.prompt
        assert "[原始愿望]\n/wish 深度 review 一下这个文件" in followup.prompt
        assert provider.peer_calls == ["coder", "eval"]
        cards = list(tx.final_card_texts)
        assert any("找出 100 个风险项" in c for c in cards)
        assert any("验真完成" in c for c in cards)
        events = await storage.ledger.list_output_events(tk, limit=500)
        finals = [
            (e.specialist, str(e.payload.get("text") or ""))
            for e in events
            if e.kind == "final"
        ]
        assert any(
            s == WISH_SPECIALIST and "找出 100 个风险项" in t for s, t in finals
        )
        steps = [
            e
            for e in events
            if e.specialist == WISH_SPECIALIST and e.kind == "step"
        ]
        assert any("read" in str(e.payload) for e in steps)

        t_wish2 = await sched.ingest(
            IngressEnvelope(
                event_id="ev_w2",
                source="feishu_dm",
                thread_key=tk,
                prompt="/wish 再看看性能怎么放大",
                reply_target=target,
            )
        )
        await _wait_tasks(sched, [t_wish2])
        await asyncio.wait_for(sched.drain(), timeout=5)
        w2 = await storage.ledger.get_task(t_wish2)
        assert w2 is not None
        assert w2.session_id != w1.session_id
    finally:
        await sched.close()
        await storage.close()


async def test_concurrent_wish_on_two_cards_not_blocked_by_worker_index(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "concurrent.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    packs = load_integration_packs(runtime)
    provider = _WishFlowProvider()
    provider.hold_wish = True
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,  # type: ignore[arg-type]
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        t_a = await sched.ingest(
            IngressEnvelope(
                event_id="ev_ca",
                source="web",
                thread_key="web:card_a",
                prompt="/wish review card A",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        t_b = await sched.ingest(
            IngressEnvelope(
                event_id="ev_cb",
                source="web",
                thread_key="web:card_b",
                prompt="/wish review card B",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(provider.both_wish_running.wait(), timeout=3)
        provider.release_wish.set()
        await _wait_tasks(sched, [t_a, t_b])
        await asyncio.wait_for(sched.drain(), timeout=5)
        for tid in (t_a, t_b):
            fu = await storage.ledger.get_child_by_call_id(
                tid, f"wish_mission_{tid}"
            )
            assert fu is not None and fu.status == TaskStatus.DONE
    finally:
        provider.release_wish.set()
        await sched.close()
        await storage.close()


async def test_bare_wish_does_not_spawn_main_followup(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "bare.db")
    runtime = NikaToolRuntime()
    packs = load_integration_packs(runtime)
    provider = _WishFlowProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,  # type: ignore[arg-type]
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        tid = await sched.ingest(
            IngressEnvelope(
                event_id="ev_bare",
                source="web",
                thread_key="web:bare",
                prompt="/wish   ",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await _wait_tasks(sched, [tid])
        await asyncio.wait_for(sched.drain(), timeout=3)
        fu = await storage.ledger.get_child_by_call_id(
            tid, f"wish_mission_{tid}"
        )
        assert fu is None
    finally:
        await sched.close()
        await storage.close()


async def test_v10_index_migrates_to_v11_allowing_concurrent_wish(
    tmp_path: Path,
) -> None:
    from nika.db import SCHEMA_SQL, NikaLedger

    db_path = tmp_path / "v10.db"
    v10_schema = SCHEMA_SQL.replace(
        "AND kind != 'consult' AND specialist NOT IN ('main', 'wish');",
        "AND kind != 'consult' AND specialist != 'main';",
    )
    conn = sqlite3.connect(db_path)
    conn.executescript(v10_schema)
    conn.execute("PRAGMA user_version = 10")
    conn.commit()
    conn.close()

    ledger = NikaLedger(db_path)
    try:
        ver = ledger._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == 11
        groups_row = ledger._conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'thread_groups'"
        ).fetchone()
        assert groups_row is not None
        sql_row = ledger._conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE name = 'tasks_running_specialist_idx'"
        ).fetchone()
        assert sql_row is not None
        assert "NOT IN ('main', 'wish')" in str(sql_row[0])
        for idx in (1, 2):
            ledger._conn.execute(
                "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
                "specialist, depth, status, prompt, created_at, updated_at) "
                "VALUES (?, ?, ?, 'ingress', 'wish', 0, 'running', "
                "'/wish x', 'now', 'now')",
                (f"t{idx}", f"s{idx}", f"web:c{idx}"),
            )
    finally:
        await ledger.close()
