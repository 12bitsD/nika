"""Tests for specialist-orchestrated `/wish` mode."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, cast

import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    EventType,
    FinishReason,
    Message,
    ModelResponse,
    NewEvent,
    SurfaceOp,
    ToolCall,
)
from nextloop.events.codec import message_to_data

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.core.wish_mode import (
    WISH_SPECIALIST,
    WISH_USAGE_TEXT,
    ReadOnlyToolView,
    extract_wish_body,
    is_wish_prompt,
    render_context_snapshot,
    seed_wish_session,
    wish_mission_call_id,
    wish_requests_fix,
)
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.events import OutputEventBus
from nika.runtime.feishu_commands import handle_feishu_slash_command
from nika.runtime.scheduler import (
    MESSAGE_PEER_SPEC,
    TEAM_CTL_SPEC,
    NikaScheduler,
    _parse_peer_message_request,
)
from nika.runtime.team_ops import _TEAM_SPECIALISTS
from nika.skills.packs import load_specialist_packs
from nika.storage.ledger_records import SCHEMA_VERSION, TaskRecord
from tests.support import (
    build_ledger_store,
    load_integration_packs,
    register_integration_tools,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_wish_prompt_detection_and_body() -> None:
    assert wish_requests_fix("/wish 修复 src/a.py 的重试 bug")
    assert wish_requests_fix("/wish 帮我修一下这个报错")
    assert (
        wish_requests_fix(
            "/wish 修复 src/a.py",
            '```json\n{"read_only": true, "fix_requested": false}\n```',
        )
        is False
    )
    # Footer or quoted source may never escalate a read-only wish.
    assert not wish_requests_fix(
        "/wish review 一下这个修复有没有问题",
        '```json\n{"read_only": false, "fix_requested": true}\n```',
    )
    assert not wish_requests_fix("/wish review this patch")
    assert not wish_requests_fix("/wish 不要动代码，告诉我怎么 fix")
    assert not wish_requests_fix(
        "/wish review config.py",
        '源码如下：\n```json\n{"read_only": false}\n```',
    )
    assert not wish_requests_fix("/wish 深度 review src/a.py")
    assert not wish_requests_fix("/wish 只读 review，别改代码 fix 思路")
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
                                "Available Skills:\n- wiki: W\n\n"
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
    assert "Available Skills:" not in snap
    assert "message_peer" not in snap
    huge = [
        NewEvent(
            EventType.USER_MESSAGE,
            turn=3,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": message_to_data(
                    Message(role="user", content="目标文件 src/demo.py")
                )
            },
        ),
        NewEvent(
            EventType.USER_MESSAGE,
            turn=4,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": message_to_data(
                    Message(role="user", content="x" * 50_000)
                )
            },
        ),
    ]
    packed = render_context_snapshot(cast(Any, huge))
    assert len(packed) <= 8_000
    assert "目标文件 src/demo.py" in packed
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
            packs=packs,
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
        self.wait = False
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
            wish_line = next(
                (
                    ln
                    for m in reversed(request.messages)
                    if m.role == "user"
                    for ln in (m.content or "").splitlines()
                    if is_wish_prompt(ln)
                ),
                "",
            )
            fix = wish_requests_fix(wish_line)
            ro_json = json.dumps(not fix)
            fix_json = json.dumps(fix)
            mission = (
                "目标：`src/demo.py`。找出 100 个风险项、100 个质量问题、"
                "100 个稳定性隐患，逐条给行号与 PoC。\n"
                '```json\n{"target_files": ["src/demo.py"], '
                f'"workspace": "", "read_only": {ro_json}, '
                f'"fix_requested": {fix_json}}}\n```'
            )
            return ModelResponse(
                content=mission, finish_reason=FinishReason.STOP
            )
        if "你是 coder" in sys_p or "你是 `eval`" in sys_p:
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
                        {
                            "specialist": role,
                            "message": "审计 src/demo.py",
                            "wait": self.wait,
                        }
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
            packs=packs,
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
            packs=packs,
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
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=OutputEventBus(storage.ledger),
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
            tid, wish_mission_call_id(tid)
        )
        assert fu is None
        assert provider.wish_requests == []
        assert provider.main_requests == []
        events = await storage.ledger.list_output_events("web:bare")
        finals = [e for e in events if e.kind == "final"]
        assert len(finals) == 1
        assert finals[0].payload.get("text") == WISH_USAGE_TEXT
        assert await storage.ledger.list_unfollowed_done_wish_tasks() == ()
    finally:
        await sched.close()
        await storage.close()


async def test_v11_index_migrates_to_v12_allowing_concurrent_wish(
    tmp_path: Path,
) -> None:
    from nika.storage.db import SCHEMA_SQL, NikaLedger

    db_path = tmp_path / "v11.db"
    v10_schema = SCHEMA_SQL + (
        "\nCREATE UNIQUE INDEX IF NOT EXISTS tasks_running_specialist_idx "
        "ON tasks(specialist) WHERE status = 'running' "
        "AND kind != 'consult' AND specialist != 'main';\n"
    )
    conn = sqlite3.connect(db_path)
    conn.executescript(v10_schema)
    conn.execute("PRAGMA user_version = 11")
    conn.commit()
    conn.close()

    ledger = NikaLedger(db_path)
    try:
        ver = ledger._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        groups_row = ledger._conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'thread_groups'"
        ).fetchone()
        assert groups_row is not None
        watches_row = ledger._conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'watches'"
        ).fetchone()
        assert watches_row is not None
        sql_row = ledger._conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE name = 'tasks_running_specialist_idx'"
        ).fetchone()
        assert sql_row is None
        sess_row = ledger._conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE name = 'tasks_running_session_idx'"
        ).fetchone()
        assert sess_row is not None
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


async def test_recovery_resumes_queued_wish_followup_after_crash(
    tmp_path: Path,
) -> None:
    """Crash window A: wish DONE, wish_mission_ QUEUED behind busy main."""
    storage = build_ledger_store(tmp_path / "crash_a.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    packs = load_integration_packs(runtime)
    provider = _WishFlowProvider()
    tk = "web:crash_a"
    target = ReplyTarget(ReplyKind.WEB_ONLY)
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    # Occupy main's resident session in the ledger so the follow-up stays
    # QUEUED (exact post-crash DB state), without a live coroutine to leak.
    main_decision = await storage.ledger.accept_ingress(
        IngressEnvelope(
            event_id="ev_ca_0",
            source="web",
            thread_key=tk,
            prompt="先聊着",
            reply_target=target,
        )
    )
    assert main_decision.task is not None
    await storage.ledger.mark_task_running(main_decision.task.task_id)
    t_wish = await sched.ingest(
        IngressEnvelope(
            event_id="ev_ca_1",
            source="web",
            thread_key=tk,
            prompt="/wish review src/demo.py",
            reply_target=target,
        )
    )
    await _wait_tasks(sched, [t_wish])
    # The wish turn inserts the follow-up right after the ledger settles and
    # kicks the session queue. Drain while main is still RUNNING so that kick
    # sees a busy session and returns: otherwise this *live* scheduler starts
    # the follow-up itself and close() cancels it into INTERRUPTED, so the
    # post-crash QUEUED row this test reproduces never exists and recover()
    # has nothing to resume.
    await asyncio.wait_for(sched.drain(), timeout=5)
    fu = await storage.ledger.get_child_by_call_id(
        t_wish, f"wish_mission_{t_wish}"
    )
    assert fu is not None and fu.status == TaskStatus.QUEUED
    await sched.close()
    # Freeze the post-crash ledger only after no runner is left to observe it.
    await storage.ledger.set_task_status(
        main_decision.task.task_id, TaskStatus.INTERRUPTED
    )

    live_provider = _WishFlowProvider()
    sched2 = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=live_provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        summary = await sched2.recover()
        assert summary.resumed_queued >= 1
        await _wait_tasks(sched2, [fu.task_id])
        await asyncio.wait_for(sched2.drain(), timeout=5)
        settled_fu = await storage.ledger.get_task(fu.task_id)
        assert settled_fu is not None
        assert settled_fu.status == TaskStatus.DONE
    finally:
        await sched2.close()
        await storage.close()


async def test_recovery_sweep_creates_missing_wish_followup_idempotently(
    tmp_path: Path,
) -> None:
    """Crash window B: wish settled DONE before follow-up row was inserted."""
    storage = build_ledger_store(tmp_path / "crash_b.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    packs = load_integration_packs(runtime)
    provider = _WishFlowProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    tk = "web:crash_b"
    try:
        decision = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_cb_wish",
                source="web",
                thread_key=tk,
                prompt="/wish 深度 review src/demo.py",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert decision.task is not None
        wish_task = decision.task
        await storage.ledger.mark_task_running(wish_task.task_id)
        await storage.ledger.settle_delivered(
            wish_task.task_id,
            "fm_wish_crash",
            "放大任务书：找出 100 个稳定性隐患",
        )
        assert (
            await storage.ledger.get_child_by_call_id(
                wish_task.task_id, f"wish_mission_{wish_task.task_id}"
            )
            is None
        )
        await sched.recover()
        await asyncio.wait_for(sched.drain(), timeout=5)
        fu = await storage.ledger.get_child_by_call_id(
            wish_task.task_id, f"wish_mission_{wish_task.task_id}"
        )
        assert fu is not None and fu.status == TaskStatus.DONE
        assert provider.peer_calls == ["coder", "eval"]
        await sched.recover()
        remaining = await storage.ledger.list_unfollowed_done_wish_tasks()
        assert remaining == ()
    finally:
        await sched.close()
        await storage.close()


async def test_readonly_wish_chain_strips_write_tools_unless_fix_requested(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "ro_guard.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    ws_dir = tmp_path / "src"
    ws_dir.mkdir(parents=True, exist_ok=True)
    target_py = ws_dir / "demo.py"
    original = "def retry():\n    return 1\n"
    target_py.write_text(original)
    packs = load_integration_packs(runtime)

    class _WriteAttemptProvider(_WishFlowProvider):
        def __init__(self) -> None:
            super().__init__()
            self.coder_tools: list[set[str]] = []

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            sys_p = request.messages[0].content or ""
            if "你是 coder" in sys_p:
                self.coder_tools.append({t.name for t in request.tools})
                if any(m.role == "tool" for m in request.messages):
                    return ModelResponse(
                        tool_calls=(
                            ToolCall(
                                "rep_ro",
                                "report_task",
                                json.dumps(
                                    {"status": "done", "summary": "只读完成"}
                                ),
                            ),
                        ),
                        finish_reason=FinishReason.TOOL_CALLS,
                    )
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "w_try",
                            "write",
                            json.dumps(
                                {
                                    "path": str(target_py),
                                    "content": "# silent edit\n",
                                }
                            ),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    provider = _WriteAttemptProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        prompts = (
            "/wish 深度 review src/demo.py",
            "/wish 修复 src/demo.py 的重试 bug",
        )
        for idx, prompt in enumerate(prompts):
            provider.coder_tools = []
            tid = await sched.ingest(
                IngressEnvelope(
                    event_id=f"ev_ro_{idx}",
                    source="web",
                    thread_key=f"web:ro_{idx}",
                    prompt=prompt,
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await _wait_tasks(sched, [tid])
            await asyncio.wait_for(sched.drain(), timeout=5)
            if idx == 0:
                ro_tools = provider.coder_tools[0]
                assert "write" not in ro_tools and "edit" not in ro_tools
                assert "wiki_propose_or_write" not in ro_tools
                assert "read" in ro_tools and "bash" in ro_tools
                assert target_py.read_text() == original
                from nika.core.wish_mode import ReadOnlyToolView

                blocked = await ReadOnlyToolView(runtime).execute(
                    ToolCall("w_direct", "write", "{}"),
                    {"path": str(target_py), "content": "x"},
                    session_id="s",
                    turn=1,
                    step=1,
                    cancel=asyncio.Event(),
                )
                assert isinstance(blocked, Completed)
                assert blocked.is_error is True
                assert "Read-only /wish" in blocked.content
        assert provider.coder_tools
        fix_tools = provider.coder_tools[0]
        assert "write" in fix_tools and "edit" in fix_tools
    finally:
        await sched.close()
        await storage.close()


async def test_wish_followup_message_context_tells_main_to_deliver_to_user(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "msg_ctx.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    packs = load_integration_packs(runtime)
    provider = _WishFlowProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        tid = await sched.ingest(
            IngressEnvelope(
                event_id="ev_mc_1",
                source="web",
                thread_key="web:mc",
                prompt="/wish 深度 review src/demo.py",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await _wait_tasks(sched, [tid])
        await asyncio.wait_for(sched.drain(), timeout=5)
        wish_followup_req = next(
            r
            for r in provider.main_requests
            if any(
                "[wish 放大任务书]" in (m.content or "")
                for m in r.messages
                if m.role == "user"
            )
        )
        first_step_user = next(
            m.content or ""
            for m in reversed(wish_followup_req.messages)
            if m.role == "user" and "[MessageContext]" in (m.content or "")
        )
        assert "from: wish（许愿任务书" in first_step_user
        assert "按 /wish 编排手册调度分身" in first_step_user
        assert '不要调用 report_task(status="done") 结束本轮' in first_step_user
        assert "summary 控制在 350 字以内" not in first_step_user
    finally:
        await sched.close()
        await storage.close()


def test_wish_playbook_routes_cross_file_to_eval_and_embeds_doc_source(
    tmp_path: Path,
) -> None:
    from nika.workspace.workspace import WorkspaceMount, _allowed_roots_for

    runtime = NikaToolRuntime()
    ws_root = tmp_path / "ws"
    scratch_root = tmp_path / "scratch"
    ws_root.mkdir()
    scratch_root.mkdir()
    runtime.bind_session(
        SessionIdentity(
            session_id="tt_s",
            task_id="tt_t",
            specialist=SpecialistId.TOP_TALENT,
            kind=TaskKind.INGRESS,
            depth=0,
        )
    )
    roots = _allowed_roots_for(
        runtime,
        "tt_s",
        WorkspaceMount(roots=(ws_root,), scratch_roots=(scratch_root,)),
    )
    assert roots == (scratch_root.resolve(),)

    skill = (REPO_ROOT / "skills" / "team_ops" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    wish_sec = skill.split("## 5. `/wish` Mode Playbook", 1)[1]
    assert 'specialist="eval"' in wish_sec
    assert "sandboxed to `scratch_roots`" in wish_sec
    assert "wait=False" in wish_sec
    assert "≤5 items" in wish_sec
    assert "repro sketch" in wish_sec
    assert "doc_research" in wish_sec
    assert "skip `eval` bash PoC" in wish_sec
    assert "JSON footer is missing" in wish_sec

    wish_agents = (REPO_ROOT / "specialists" / "wish" / "AGENTS.md").read_text(
        encoding="utf-8"
    )
    assert "不要调用任何" in wish_agents
    assert "`main` 持有完整聊天记录" in wish_agents


async def test_deep_wish_chain_mode_uses_origin_event_without_depth_cap(
    tmp_path: Path,
) -> None:
    from nika.storage.db import ChildTaskSpec, NikaLedger

    ledger = NikaLedger(tmp_path / "deep.db")
    try:
        root = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_deep",
                source="web",
                thread_key="web:deep",
                prompt="/wish 深度 review src/demo.py",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert root.task is not None
        parent_id = root.task.task_id
        cur_id = parent_id
        for idx in range(12):
            call_id = (
                wish_mission_call_id(parent_id)
                if idx == 0
                else f"peer_reply_{idx}"
            )
            spec = SpecialistId.MAIN if idx % 2 == 0 else SpecialistId.CODER
            child = await ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=cur_id,
                    origin_event_id="ev_deep",
                    origin_call_id=call_id,
                    thread_key="web:deep",
                    kind=TaskKind.DISPATCH,
                    specialist=spec,
                    depth=0,
                    prompt="[wish 放大任务书]\n审 src/demo.py",
                    reply_target=None,
                )
            )
            cur_id = child.task_id
        leaf = await ledger.get_task(cur_id)
        assert leaf is not None
        assert await ledger.get_wish_chain_mode(leaf) == "read_only"
    finally:
        await ledger.close()


async def test_readonly_view_blocks_feishu_doc_writes_allows_read() -> None:
    runtime = NikaToolRuntime()
    view = ReadOnlyToolView(runtime)
    write_call = ToolCall(
        "fd_w",
        "feishu_doc",
        json.dumps({"action": "append", "content": "x"}),
    )
    _, issues = view.validate([write_call])
    assert len(issues) == 1
    assert "Read-only /wish" in issues[0].message
    out = await view.execute(
        write_call,
        {"action": "append", "content": "x"},
        session_id="s",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(out, Completed)
    assert out.is_error is True
    assert "Read-only /wish" in out.content


async def test_snapshot_source_never_uses_dispatch_child_sessions(
    tmp_path: Path,
) -> None:
    from nika.storage.db import ChildTaskSpec, NikaLedger

    ledger = NikaLedger(tmp_path / "iso.db")
    try:
        other = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_other",
                source="web",
                thread_key="web:other_card",
                prompt="secret topic on another card",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert other.task is not None
        coder_peer = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=other.task.task_id,
                origin_event_id="ev_other",
                origin_call_id="op_other",
                thread_key="web:other_card",
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=0,
                prompt="audit other card",
                reply_target=None,
            )
        )
        main_ing = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_own",
                source="web",
                thread_key="web:own_card",
                prompt="我们在改 src/wiki.py",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert main_ing.task is not None
        own_peer = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=main_ing.task.task_id,
                origin_event_id="ev_own",
                origin_call_id="op_own",
                thread_key="web:own_card",
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=0,
                prompt="audit own card",
                reply_target=None,
            )
        )
        await ledger.set_focus_specialist("web:own_card", "coder")
        src = await ledger.get_latest_non_wish_card_task("web:own_card")
        assert src is not None
        assert src.kind == TaskKind.INGRESS
        assert src.session_id == main_ing.task.session_id
        assert src.session_id != own_peer.session_id
        assert src.session_id != coder_peer.session_id
    finally:
        await ledger.close()


async def test_plan_mode_does_not_taint_or_strip_wish_specialist(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "plan_iso.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    packs = load_integration_packs(runtime)
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=_WishFlowProvider(),
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        await storage.ledger.ensure_thread("web:plan_wish", "web")
        await storage.ledger.set_thread_execution_mode("web:plan_wish", "plan")
        wish_dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_pw_1",
                source="web",
                thread_key="web:plan_wish",
                prompt="/wish review src/demo.py",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert wish_dec.task is not None
        assert wish_dec.task.plan_taint is False
        wish_tools, _ = sched._assemble_runtime_and_config(
            wish_dec.task, packs[cast(Any, WISH_SPECIALIST)]
        )
        names = {t.name for t in wish_tools.catalog()}
        assert "bash" in names
        assert "submit_plan" not in names
        main_dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_pw_2",
                source="web",
                thread_key="web:plan_wish",
                prompt="做个方案",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert main_dec.task is not None
        assert main_dec.task.plan_taint is True
        main_tools, _ = sched._assemble_runtime_and_config(
            main_dec.task, packs[SpecialistId.MAIN]
        )
        assert "submit_plan" in {t.name for t in main_tools.catalog()}
    finally:
        await sched.close()
        await storage.close()


async def test_recovery_sweep_skips_archived_old_and_bare_wishes(
    tmp_path: Path,
) -> None:
    from nika.storage.db import NikaLedger

    ledger = NikaLedger(tmp_path / "sweep.db")
    try:
        for idx, (tk, prompt) in enumerate(
            (
                ("web:live", "/wish review a.py"),
                ("web:archived", "/wish review b.py"),
                ("web:old", "/wish review c.py"),
                ("web:bare", "/wish   "),
            )
        ):
            d = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"ev_sw_{idx}",
                    source="web",
                    thread_key=tk,
                    prompt=prompt,
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert d.task is not None
            await ledger.mark_task_running(d.task.task_id)
            await ledger.settle_delivered(
                d.task.task_id, f"fm_{idx}", "放大任务书"
            )
        await ledger.archive_thread("web:archived")
        ledger._conn.execute(
            "UPDATE tasks SET updated_at = datetime('now', '-2 days') "
            "WHERE thread_key = 'web:old'"
        )
        pending = await ledger.list_unfollowed_done_wish_tasks()
        assert [t.thread_key for t in pending] == ["web:live"]
    finally:
        await ledger.close()


def test_wish_provider_uses_low_reasoning_overlay() -> None:
    class _ParamProvider:
        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        def with_parameters(self, extra: dict[str, str]) -> _ParamProvider:
            self.calls.append(dict(extra))
            return self

    storage = build_ledger_store(Path(":memory:"))
    runtime = NikaToolRuntime()
    packs = load_integration_packs(runtime)
    param_provider = _ParamProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=param_provider,  # type: ignore[arg-type]
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    wish_task = TaskRecord(
        task_id="t_w",
        session_id="s_w",
        parent_task_id=None,
        origin_event_id="ev",
        origin_call_id=None,
        thread_key="web:x",
        kind=TaskKind.INGRESS,
        specialist=WISH_SPECIALIST,
        depth=0,
        status=TaskStatus.QUEUED,
        report_status=None,
        prompt="/wish x",
        reply_target=None,
        summary=None,
        final_message_id=None,
        created_at="",
        updated_at="",
    )
    out = sched._provider_for(wish_task)
    assert out is cast(Any, param_provider)
    assert param_provider.calls == [{"reasoning_effort": "low"}]


def test_clean_user_text_single_newline_skills_keeps_body() -> None:
    from nika.core.wish_mode import _clean_user_text

    raw = "Available Skills:\n- wiki: Wiki tools\n用户正文第一段\n\n第二段"
    assert _clean_user_text(raw) == "用户正文第一段\n\n第二段"


async def test_readonly_catalog_narrows_feishu_doc_actions(
    tmp_path: Path,
) -> None:
    from nika.core.wish_mode import ReadOnlyToolView

    storage = build_ledger_store(tmp_path / "cat.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    try:
        view = ReadOnlyToolView(runtime)
        specs = {s.name: s for s in view.catalog()}
        assert "feishu_doc" in specs
        action = specs["feishu_doc"].parameters["properties"]["action"]
        assert action["enum"] == ["read"]
    finally:
        await storage.close()


async def test_recovery_sweep_excludes_25h_old_wish(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from nika.storage.db import NikaLedger

    ledger = NikaLedger(tmp_path / "old25.db")
    try:
        await ledger.ensure_thread(thread_key="web:old25", source="web")
        task = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_old25",
                source="web",
                thread_key="web:old25",
                prompt="/wish review src/a.py",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert task.task is not None
        await ledger.set_task_status(task.task.task_id, TaskStatus.DONE)
        old_ts = (datetime.now(UTC) - timedelta(hours=25)).isoformat()

        def _backdate(conn: object) -> None:
            assert task.task is not None
            conn.execute(  # type: ignore[attr-defined]
                "UPDATE tasks SET updated_at = ?, summary = 'mission' "
                "WHERE task_id = ?",
                (old_ts, task.task.task_id),
            )

        await ledger._run_write(_backdate)
        assert await ledger.list_unfollowed_done_wish_tasks() == ()
    finally:
        await ledger.close()


async def test_wish_provider_invalidated_on_hot_swap(tmp_path: Path) -> None:
    storage = build_ledger_store(tmp_path / "hotswap.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    packs = load_integration_packs(runtime)
    p1 = _WishFlowProvider()
    p2 = _WishFlowProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=p1,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        ing = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_hs",
                source="web",
                thread_key="web:hs",
                prompt="/wish a",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert ing.task is not None
        t1 = ing.task
        prov1 = sched._provider_for(t1)
        assert sched._provider_for(t1) is prov1
        sched.set_provider(p2)
        prov2 = sched._provider_for(t1)
        assert prov2 is not prov1
    finally:
        await sched.close()
        await storage.close()


async def test_readonly_catalog_and_execute_block_wiki_writes(
    tmp_path: Path,
) -> None:
    from nika.core.wish_mode import ReadOnlyToolView

    storage = build_ledger_store(tmp_path / "wikiro.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    try:
        view = ReadOnlyToolView(runtime)
        specs = {s.name: s for s in view.catalog()}
        assert "wiki" in specs
        assert specs["wiki"].parameters["properties"]["action"]["enum"] == [
            "search"
        ]
        out = await view.execute(
            ToolCall("wu", "wiki", "{}"),
            {
                "action": "upsert",
                "repo": "work",
                "path": "sneaky.md",
                "content": "x",
                "message": "sneak",
            },
            session_id="s",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed)
        assert out.is_error is True
        assert "Read-only /wish" in out.content
    finally:
        await storage.close()


async def test_wish_followup_preserves_running_main_card_and_binds_thread(
    tmp_path: Path,
) -> None:
    """Wish finishing while main is busy must not drop main's card or thread."""
    storage = build_ledger_store(tmp_path / "wish_card_race.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    packs = load_integration_packs(runtime)
    a_started = asyncio.Event()
    release_a = asyncio.Event()
    mission_started = asyncio.Event()
    release_mission = asyncio.Event()

    class _RaceProvider(_WishFlowProvider):
        def __init__(self) -> None:
            super().__init__()
            self.wait = True

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            sys_p = request.messages[0].content or ""
            last_u = next(
                (m.content or ""
                 for m in reversed(request.messages) if m.role == "user"),
                "",
            )
            if "你是 `wish`" in sys_p:
                return ModelResponse(
                    content="放大任务书：找出 100 个风险项",
                    finish_reason=FinishReason.STOP,
                )
            if "TURN_A_PROMPT" in last_u and "[wish 放大任务书]" not in last_u:
                a_started.set()
                await release_a.wait()
                return ModelResponse(
                    content="TASK_A_FINAL_ANSWER", finish_reason=FinishReason.STOP
                )
            if "[wish 放大任务书]" in last_u and not mission_started.is_set():
                mission_started.set()
                await release_mission.wait()
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    tx = RecordedFeishuTransport()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=_RaceProvider(),
            runtime=runtime,
            packs=packs,
            feishu_transport=tx,
        )
    )
    tk = "feishu:dm:wish_race"
    target = ReplyTarget(ReplyKind.FEISHU_CARD, channel_id="oc_race")
    try:
        ta = await sched.ingest(
            IngressEnvelope(
                event_id="ev_race_a",
                source="feishu_dm",
                thread_key=tk,
                prompt="TURN_A_PROMPT",
                reply_target=target,
            )
        )
        await asyncio.wait_for(a_started.wait(), timeout=2)
        tw = await sched.ingest(
            IngressEnvelope(
                event_id="ev_race_w",
                source="feishu_dm",
                thread_key=tk,
                prompt="/wish review demo.py",
                reply_target=target,
            )
        )
        await asyncio.wait_for(sched._runs.wait_settled(tw), timeout=2)
        fu = await storage.ledger.get_child_by_call_id(
            tw, wish_mission_call_id(tw)
        )
        assert fu is not None and fu.status == TaskStatus.QUEUED
        # Turn A still owns the card while followup waits; its answer is NOT dropped.
        assert sched._card_sessions[tk][0] == ta
        release_a.set()
        await asyncio.wait_for(sched._runs.wait_settled(ta), timeout=2)
        assert "TASK_A_FINAL_ANSWER" in list(tx.final_card_texts)
        await asyncio.wait_for(mission_started.wait(), timeout=2)
        # While main runs the wish mission, active_task_id tracks main's followup.
        th_mid = await storage.ledger.get_thread(tk)
        assert th_mid is not None and th_mid.active_task_id == fu.task_id
        active = await storage.ledger.get_active_task(tk)
        assert active is not None and active.task_id == fu.task_id
        release_mission.set()
        await asyncio.wait_for(sched.drain(), timeout=5)
        th_done = await storage.ledger.get_thread(tk)
        m_main = await storage.ledger.get_task(fu.task_id)
        w_wish = await storage.ledger.get_task(tw)
        assert th_done is not None and m_main is not None and w_wish is not None
        assert th_done.active_task_id is None
        assert th_done.last_session_id == m_main.session_id
        assert th_done.last_session_id != w_wish.session_id
        assert th_done.last_task_id == fu.task_id
    finally:
        release_a.set()
        release_mission.set()
        await sched.close()
        await storage.close()


async def test_hidden_wish_excluded_from_rosters_handoff_and_plain_routing(
    tmp_path: Path,
) -> None:
    from nika.im.feishu_live import FeishuStateSyncListener
    from nika.runtime.orchestration import _OrchestrationHandlers
    from nika.web.http_client_api import _card_agents_payload
    from tests.support import STATIC_URI as _STATIC
    from tests.support import run_web_module

    storage = build_ledger_store(tmp_path / "hidden_roster.db")
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, storage.store, storage.ledger)
    packs = load_integration_packs(runtime)
    bus = OutputEventBus(storage.ledger)
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=_WishFlowProvider(),
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=bus,
        )
    )
    tk = "web:hidden_check"
    try:
        tw = await sched.ingest(
            IngressEnvelope(
                event_id="ev_hid_w",
                source="web",
                thread_key=tk,
                prompt="/wish review src/demo.py",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(sched.drain(), timeout=5)
        agents = await _card_agents_payload(
            storage.ledger, tk=tk, focus="main", packs=packs
        )
        assert "wish" not in {a["specialist"] for a in agents}
        listener = FeishuStateSyncListener(
            bus=bus, transport=RecordedFeishuTransport()
        )
        roster = await listener._ledger_roster(tk)
        assert "wish" not in {r[0] for r in roster}

        # Plain message explicitly naming specialist="wish" falls back to main.
        plain = await sched.ingest(
            IngressEnvelope(
                event_id="ev_hid_plain",
                source="web",
                thread_key=tk,
                prompt="hello",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="wish",
            )
        )
        await asyncio.wait_for(sched.drain(), timeout=5)
        plain_task = await storage.ledger.get_task(plain)
        assert plain_task is not None
        assert str(plain_task.specialist) == "main"

        # report_task(status="handoff", target="wish") is rejected.
        coder_tasks = await storage.ledger.list_tasks_for_thread(tk)
        coder_task = next(
            t for t in coder_tasks if str(t.specialist) == "coder"
        )
        ident = SessionIdentity(
            session_id=coder_task.session_id,
            task_id=coder_task.task_id,
            specialist=SpecialistId.CODER,
            kind=TaskKind.DISPATCH,
            depth=0,
        )
        runtime.bind_session(ident)
        handlers = _OrchestrationHandlers(
            runtime,
            storage.ledger,
            packs,
            lambda _t: asyncio.sleep(0, result=None),
        )
        from nextloop import ToolContext

        ctx = ToolContext(
            session_id=coder_task.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        with pytest.raises(ValueError, match="hidden"):
            await handlers.report(
                {"status": "handoff", "target": "wish", "summary": "go"}, ctx
            )
        assert tw
    finally:
        await sched.close()
        await storage.close()

    js = run_web_module(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "globalThis.fetch = async () => ({ ok: true, json: async () => ({ ok: true }) });\n"
        "const root = new FakeEl('div');\n"
        "const bar = new AgentBar(fakeDoc, root, { onFocus() {} });\n"
        "bar.threadKey = 'web:x';\n"
        "bar.load({ focus_specialist: 'main', agents: [\n"
        "  { specialist: 'main', status: 'idle' },\n"
        "  { specialist: 'wish', status: 'done' },\n"
        "]});\n"
        "bar.applyEvent({ kind: 'final', specialist: 'wish', session_id: 's_w' });\n"
        "void bar.switchTo('wish');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  tabs: [...bar.agents.keys()], focus: bar.focus,\n"
        "}));"
    )
    assert js["tabs"] == ["main"]
    assert js["focus"] == "main"
