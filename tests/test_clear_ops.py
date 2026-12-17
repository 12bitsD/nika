"""Adversarial and end-to-end tests for `/clear` (in-place EPOCH)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    ApprovalPolicy,
    Event,
    EventStore,
    EventType,
    LoopConfig,
    Message,
    NewEvent,
    SurfaceOp,
    ToolCall,
    ToolEffect,
    ToolSpec,
    ValidatedCall,
)
from nextloop.adapters.capabilities import attach_writer_with_check
from nextloop.events.approval import (
    approval_requested_event,
    make_approval_request,
)
from nextloop.events.codec import message_to_data
from nextloop.events.project import (
    make_working_context_message,
    project_events,
)
from nextloop.events.repair import repair_events

from nika.contracts import (
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.runtime.clear_ops import clear_for_session
from nika.runtime.compact_ops import maintenance_lock_for
from nika.runtime.feishu_commands import handle_feishu_slash_command
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import ChildTaskSpec
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import (
    REPO_ROOT,
    StaticModelProvider,
    build_ledger_store,
    make_minimal_packs,
    make_scheduler_deps,
)

_STATIC = Path(REPO_ROOT) / "src/nika/web/static"


def _packs() -> Any:
    return make_minimal_packs(
        SpecialistId.MAIN, SpecialistId.CODER, SpecialistId.EVAL
    )


def _user_ev(turn: int, text: str, *, input_id: str = "") -> NewEvent:
    payload: dict[str, Any] = {
        "message": message_to_data(Message("user", text))
    }
    if input_id:
        payload["input_id"] = input_id
    return NewEvent(
        EventType.USER_MESSAGE,
        turn,
        1,
        surface_op=SurfaceOp.APPEND,
        payload=payload,
    )


def _assistant_ev(
    turn: int, text: str, *, calls: Sequence[ToolCall] = ()
) -> NewEvent:
    return NewEvent(
        EventType.ASSISTANT_MESSAGE,
        turn,
        1,
        surface_op=SurfaceOp.APPEND,
        payload={
            "message": message_to_data(
                Message("assistant", text, tool_calls=tuple(calls))
            )
        },
    )


def _closed_turn(turn: int = 1, text_size: int = 4_000) -> list[NewEvent]:
    text = f"turn{turn} secret_context " * max(4, text_size // 22)
    call = ToolCall(call_id=f"c{turn}", name="read", arguments='{"path":"a"}')
    return [
        NewEvent(
            EventType.INPUT_ACCEPTED,
            turn,
            0,
            payload={"input_id": f"in{turn}", "content": text},
        ),
        NewEvent(EventType.TURN_START, turn, 0),
        NewEvent(EventType.STEP_START, turn, 1),
        _user_ev(turn, text, input_id=f"in{turn}"),
        _assistant_ev(turn, f"answer_{turn} " * 120, calls=[call]),
        NewEvent(
            EventType.TOOL_CALL,
            turn,
            1,
            payload={"call_id": f"c{turn}", "name": "read", "arguments": "{}"},
        ),
        NewEvent(
            EventType.TOOL_RESULT,
            turn,
            1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "call_id": f"c{turn}",
                "name": "read",
                "outcome": {"kind": "completed", "result": "TOOL_SECRET"},
                "message": message_to_data(
                    Message(
                        "tool",
                        "TOOL_SECRET",
                        tool_call_id=f"c{turn}",
                        name="read",
                    )
                ),
            },
        ),
        NewEvent(EventType.STEP_END, turn, 1, payload={"status": "final"}),
        NewEvent(
            EventType.TURN_END, turn, 1, payload={"status": "succeeded"}
        ),
    ]


async def _write_events(
    store: EventStore, sid: str, drafts: Sequence[NewEvent]
) -> tuple[Event, ...]:
    epoch, seq, _ = await store.attach_writer(sid, force=True)
    if drafts:
        await store.append(sid, epoch, seq + 1, drafts)
    return tuple(await store.load_recovery(sid))


async def _seed_done_specialist(
    sched: NikaScheduler,
    tk: str,
    role: str = "coder",
    *,
    event_suffix: str = "1",
) -> str:
    task = await sched._deps.ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id=f"ev_seed_{role}_{event_suffix}",
            origin_call_id=None,
            thread_key=tk,
            kind=TaskKind.DISPATCH,
            specialist=role,
            depth=0,
            prompt=f"seed {role}",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    await sched._deps.ledger.set_task_status(task.task_id, TaskStatus.DONE)
    await _write_events(sched._deps.store, task.session_id, _closed_turn())
    return task.session_id


def _project_texts(surface: Sequence[Event], sid: str) -> tuple[str, Any]:
    proj = project_events(
        surface,
        session_id=sid,
        turn=10,
        step=1,
        config=LoopConfig(system_prompt="coder"),
        tools=(),
    )
    return "\n".join(m.content for m in proj.request.messages), proj


async def test_clear_epoch_drops_history_and_working_context(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_basic"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk)
        wc = make_working_context_message(
            "TOP_SECRET_WORKING_CONTEXT", scope="session"
        )
        await _write_events(
            storage.store,
            sid,
            [
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": message_to_data(wc),
                        "working_context": wc.provider_data["working_context"],
                    },
                )
            ],
        )
        before_surface = tuple(await storage.store.load_surface(sid))
        _, before_proj = _project_texts(before_surface, sid)
        assert before_proj.working_context is not None

        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is True
        assert res["action"] == "clear"
        assert res["after_tokens"] < res["before_tokens"]

        surface = tuple(await storage.store.load_surface(sid))
        assert len(surface) == 1
        assert surface[0].event_type == EventType.COMPACTION
        assert surface[0].surface_op == SurfaceOp.EPOCH
        text, proj = _project_texts(surface, sid)
        assert "secret_context" not in text
        assert "answer_1" not in text
        assert "TOOL_SECRET" not in text
        assert "TOP_SECRET_WORKING_CONTEXT" not in text
        assert proj.working_context is None

        # Second clear is idempotent: no extra EPOCH appended.
        res2 = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res2["ok"] is True
        assert res2["before_tokens"] == res2["after_tokens"]
        assert len(await storage.store.load_surface(sid)) == 1
    finally:
        await sched.close()
        await storage.close()


async def test_main_running_clears_idle_peer_via_team_ctl_and_message_peer(
    tmp_path: Path,
) -> None:
    provider = StaticModelProvider("fresh review done")
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, runtime, packs=_packs())
    )
    tk = "web:clear_from_main"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_main_run",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="orchestrate",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.mark_task_running(main_task.task_id)
        thread = await sched._deps.ledger.get_thread(tk)
        assert thread is not None and thread.active_task_id == main_task.task_id
        sid = await _seed_done_specialist(sched, tk, "coder")
        eval_sid = await _seed_done_specialist(sched, tk, "eval")

        ident = SessionIdentity(
            session_id=main_task.session_id,
            task_id=main_task.task_id,
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        scoped = runtime.scope(ident, frozenset({"team_ctl", "message_peer"}))

        # 1) team_ctl(action="clear") while main itself is RUNNING.
        out = await scoped.execute(
            ToolCall("tc1", "team_ctl", '{"action":"clear","specialist":"eval"}'),
            {"action": "clear", "specialist": "eval"},
            session_id=main_task.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert getattr(out, "is_error", False) is False
        assert "eval" in str(getattr(out, "content", ""))
        eval_surface = await storage.store.load_surface(eval_sid)
        assert len(eval_surface) == 1
        assert eval_surface[0].surface_op == SurfaceOp.EPOCH

        # 2) message_peer(clear_context=True) atomically clears then dispatches.
        out2 = await scoped.execute(
            ToolCall(
                "tc2",
                "message_peer",
                json.dumps(
                    {
                        "specialist": "coder",
                        "message": "review fresh diff",
                        "clear_context": True,
                    }
                ),
            ),
            {
                "specialist": "coder",
                "message": "review fresh diff",
                "clear_context": True,
            },
            session_id=main_task.session_id,
            turn=1,
            step=2,
            cancel=asyncio.Event(),
        )
        assert getattr(out2, "is_error", False) is False
        assert "task_id=" in str(getattr(out2, "content", ""))
        coder_surface = tuple(await storage.store.load_surface(sid))
        assert len(coder_surface) == 1
        assert coder_surface[0].surface_op == SurfaceOp.EPOCH

        await sched._deps.ledger.set_task_status(
            main_task.task_id, TaskStatus.DONE
        )
        await sched.drain()
        coder_reqs = [
            "\n".join(m.content for m in req.messages)
            for req in provider.requests
            if any("review fresh diff" in m.content for m in req.messages)
        ]
        assert coder_reqs, "coder follow-up should have called the model"
        sent = coder_reqs[0]
        assert "secret_context" not in sent
        assert "TOOL_SECRET" not in sent
    finally:
        await sched.close()
        await storage.close()


async def test_clear_rejects_busy_target_and_message_peer_fails_closed(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider(), runtime, packs=_packs())
    )
    tk = "web:clear_busy"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_main_busy",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="orchestrate",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.set_task_status(
            main_task.task_id, TaskStatus.DONE
        )
        coder_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_coder_busy",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="running work",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        sid = coder_task.session_id
        await _write_events(storage.store, sid, _closed_turn())
        before_history = await storage.store.load_recovery(sid)

        # Queued target task -> busy.
        res_q = await clear_for_session(
            sched, thread_key=tk, specialist="coder"
        )
        assert res_q["ok"] is False and res_q["code"] == "session_busy"

        # Running target task -> busy, and message_peer(clear_context=True)
        # must fail closed without creating a new child task.
        await sched._deps.ledger.mark_task_running(coder_task.task_id)
        res_r = await clear_for_session(
            sched, thread_key=tk, specialist="coder"
        )
        assert res_r["ok"] is False and res_r["code"] == "session_busy"

        ident = SessionIdentity(
            session_id=main_task.session_id,
            task_id=main_task.task_id,
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        scoped = runtime.scope(ident, frozenset({"message_peer"}))
        out = await scoped.execute(
            ToolCall(
                "tc_busy",
                "message_peer",
                '{"specialist":"coder","message":"should not dispatch","clear_context":true}',
            ),
            {
                "specialist": "coder",
                "message": "should not dispatch",
                "clear_context": True,
            },
            session_id=main_task.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        text = str(getattr(out, "content", ""))
        assert "session_busy" in text or "正在运行" in text
        tasks = await sched._deps.ledger.list_tasks_for_thread(tk)
        assert [t.task_id for t in tasks if t.specialist == "coder"] == [
            coder_task.task_id
        ]
        assert await storage.store.load_recovery(sid) == before_history
        await sched._deps.ledger.set_task_status(
            coder_task.task_id, TaskStatus.FAILED
        )
    finally:
        await sched.close()
        await storage.close()


async def test_clear_rejects_active_approval_and_concurrent_inputs(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import nika.runtime.clear_ops as clear_ops_mod

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_guards"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_guard",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="awaiting approval",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        sid = task.session_id
        await _write_events(storage.store, sid, _closed_turn())
        await sched._deps.ledger.mark_task_running(task.task_id)
        await sched._deps.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        spec = ToolSpec(
            name="bash",
            description="run",
            parameters={"type": "object", "properties": {}},
            effect=ToolEffect.NON_IDEMPOTENT,
            approval=ApprovalPolicy(version="1"),
        )
        call = ToolCall(
            call_id="c1",
            name="bash",
            arguments='{"command":"ls"}',
            operation_id="op1",
        )
        req = make_approval_request(
            [ValidatedCall(call=call, spec=spec, arguments={"command": "ls"})],
            turn=1,
            step=1,
        )
        assert req is not None
        await _write_events(storage.store, sid, [approval_requested_event(req)])
        seq_before = (await storage.store.load_recovery(sid))[-1].seq
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is False and res["code"] == "approval_pending"
        assert (await storage.store.load_recovery(sid))[-1].seq == seq_before

        # Resolve the active approval, then inject a concurrent INPUT_ACCEPTED
        # between preflight and CAS: clear must abort without writing EPOCH.
        await sched._deps.ledger.set_task_status(task.task_id, TaskStatus.DONE)
        await _write_events(
            storage.store,
            sid,
            [
                NewEvent(
                    EventType.APPROVAL_REJECTED,
                    1,
                    1,
                    payload={
                        "approval_id": req.approval_id,
                        "origin_turn": 1,
                        "origin_step": 1,
                        "decisions": {"op1": False},
                    },
                )
            ],
        )
        real_cas = attach_writer_with_check

        async def _steer_during_cas(
            store: Any, session_id: str, check: Any, **kw: Any
        ) -> Any:
            await _write_events(
                store,
                session_id,
                [
                    NewEvent(
                        EventType.INPUT_ACCEPTED,
                        2,
                        0,
                        payload={"input_id": "live_steer", "content": "new human msg"},
                    )
                ],
            )
            return await real_cas(store, session_id, check, **kw)

        monkeypatch.setattr(
            clear_ops_mod, "attach_writer_with_check", _steer_during_cas
        )
        res2 = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res2["ok"] is False and res2["code"] == "concurrent_update"
        assert not any(
            e.surface_op == SurfaceOp.EPOCH
            for e in await storage.store.load_recovery(sid)
        )
    finally:
        await sched.close()
        await storage.close()


async def test_clear_repairs_interrupted_turn_before_epoch(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_repair"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk)
        # Simulate a crashed turn 2 with an unclosed tool call.
        call = ToolCall(call_id="c2", name="bash", arguments='{"command":"ls"}')
        await _write_events(
            storage.store,
            sid,
            [
                NewEvent(EventType.TURN_START, 2, 0),
                NewEvent(EventType.STEP_START, 2, 1),
                _user_ev(2, "crash turn", input_id="in2"),
                _assistant_ev(2, "", calls=[call]),
                NewEvent(
                    EventType.TOOL_CALL,
                    2,
                    1,
                    payload={
                        "call_id": "c2",
                        "name": "bash",
                        "arguments": "{}",
                        "resources": ["bash"],
                    },
                ),
            ],
        )
        history = await storage.store.load_recovery(sid)
        assert repair_events(history).interrupted_turns == (2,)

        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is True
        after_history = await storage.store.load_recovery(sid)
        assert repair_events(after_history).interrupted_turns == ()
        surface = tuple(await storage.store.load_surface(sid))
        assert len(surface) == 1
        assert surface[0].surface_op == SurfaceOp.EPOCH
    finally:
        await sched.close()
        await storage.close()


async def test_clear_cas_concurrent_write_rolls_back(
    tmp_path: Path, monkeypatch: Any
) -> None:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_cas"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk)
        real_attach = attach_writer_with_check

        async def _racing_attach(
            store: Any, session_id: str, check: Any, **kwargs: Any
        ) -> Any:
            epoch, seq, _ = await store.attach_writer(session_id)
            await store.append(
                session_id,
                epoch,
                seq + 1,
                [
                    NewEvent(
                        EventType.USER_MESSAGE,
                        2,
                        1,
                        surface_op=SurfaceOp.APPEND,
                        payload={
                            "message": message_to_data(
                                Message("user", "concurrent human input")
                            )
                        },
                    )
                ],
            )
            return await real_attach(store, session_id, check, **kwargs)

        monkeypatch.setattr(
            "nika.runtime.clear_ops.attach_writer_with_check", _racing_attach
        )
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is False and res["code"] == "concurrent_update"
        history = await storage.store.load_recovery(sid)
        assert not any(e.surface_op == SurfaceOp.EPOCH for e in history)
        assert "concurrent human input" in str(history[-1].payload)
    finally:
        await sched.close()
        await storage.close()


@asynccontextmanager
async def _http_client(deps: HttpDaemonDeps) -> AsyncIterator[httpx.AsyncClient]:
    app = create_http_app(deps)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    login = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", login.cookies["nika_session"])
    try:
        yield client
    finally:
        await client.aclose()


async def test_web_post_control_and_feishu_slash_clear_routes(
    tmp_path: Path,
) -> None:
    from nika.im.feishu import FeishuAdapter

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "feishu:dm:oc_clear"
    try:
        await sched._deps.ledger.ensure_thread(tk, "feishu")
        coder_sid = await _seed_done_specialist(sched, tk, "coder", event_suffix="a")
        main_sid = await _seed_done_specialist(sched, tk, "main", event_suffix="b")

        deps = HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(scheduler=sched, allowlist=frozenset()),
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=sched._deps.ledger,
            scheduler=sched,
            event_bus=sched._deps.event_bus,
        )
        async with _http_client(deps) as client:
            res = await client.post(
                f"/api/threads/{tk}/control",
                json={"action": "clear", "target": "coder"},
            )
            assert res.status_code == 200
            body = res.json()
            assert body["ok"] is True and body["action"] == "clear"
            assert body["context"]["session_id"] == coder_sid
        surface = await storage.store.load_surface(coder_sid)
        assert len(surface) == 1 and surface[0].surface_op == SurfaceOp.EPOCH

        # Feishu `/clear` clears the focused specialist (main by default).
        reply = await handle_feishu_slash_command(
            "/clear", thread_key=tk, actor_id="ou_u", scheduler=sched
        )
        assert reply is not None and "已清空" in reply
        main_surface = await storage.store.load_surface(main_sid)
        assert len(main_surface) == 1
        assert main_surface[0].surface_op == SurfaceOp.EPOCH

        # `/clear coder` after new history + unknown role guard.
        await _write_events(storage.store, coder_sid, _closed_turn(turn=5))
        reply2 = await handle_feishu_slash_command(
            "/clear coder", thread_key=tk, actor_id="ou_u", scheduler=sched
        )
        assert reply2 is not None and "coder" in reply2 and "已清空" in reply2
        assert len(await storage.store.load_surface(coder_sid)) == 1

        bad = await handle_feishu_slash_command(
            "/clear nonexistent", thread_key=tk, actor_id="ou_u", scheduler=sched
        )
        assert bad is not None and "未知分身" in bad

        # File paths like `/clear/notes.md` are not intercepted as commands.
        passthrough = await handle_feishu_slash_command(
            "/clear/notes.md", thread_key=tk, actor_id="ou_u", scheduler=sched
        )
        assert passthrough is None
    finally:
        await sched.close()
        await storage.close()


def _run_node(script: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return dict(json.loads(proc.stdout))


def test_web_slash_clear_router_and_hud() -> None:
    out = _run_node(
        f"import {{ RESERVED_SLASH_NAMES }} from '{_STATIC}/slash_skills.js';\n"
        f"import {{ SlashCommandRouter }} from '{_STATIC}/slash_commands.js';\n"
        f"import {{ buildSlashDefinitions, buildRootCommands }} from '{_STATIC}/palette_items.js';\n"
        "const calls = [];\n"
        "const actions = { clearContext: (arg) => calls.push(arg || '') };\n"
        "const defs = buildSlashDefinitions(actions);\n"
        "const roots = buildRootCommands(() => ({ specialist: 'main' }), actions);\n"
        "const router = new SlashCommandRouter(null, {\n"
        "  clearContext: (arg) => calls.push('router:' + (arg || '')),\n"
        "  slashCommands: () => defs,\n"
        "});\n"
        "const r1 = router.execute('/clear');\n"
        "const r2 = router.execute('/clear coder');\n"
        "const r3 = router.execute('/clear/notes.md');\n"
        "const r4 = router.execute('/clear.py');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  r1, r2, r3, r4, calls,\n"
        "  reserved: RESERVED_SLASH_NAMES.has('clear'),\n"
        "  inSlash: defs.some((d) => d.cmd === '/clear'),\n"
        "  inRoot: roots.some((d) => d.hint === '/clear'),\n"
        "}));"
    )
    assert out["r1"] == "handled"
    assert out["r2"] == "handled"
    assert out["r3"] is False
    assert out["r4"] is False
    assert out["calls"] == ["router:", "router:coder"]
    assert out["reserved"] is True
    assert out["inSlash"] is True
    assert out["inRoot"] is True

    hud_out = _run_node(
        f"import {{ ContextHudController }} from '{_STATIC}/context_hud.js';\n"
        "const posts = [];\n"
        "const notes = [];\n"
        "let failNext = false;\n"
        "const doc = { addEventListener: () => {}, getElementById: () => null };\n"
        "const win = { setTimeout: () => 1, clearTimeout: () => {} };\n"
        "const hud = new ContextHudController(doc, win, {\n"
        "  api: async (path, opts) => {\n"
        "    posts.push({ path, body: JSON.parse(opts.body) });\n"
        "    const payload = failNext\n"
        "      ? { ok: false, action: 'clear', error: '分身正在运行' }\n"
        "      : { ok: true, action: 'clear', context: { session_id: 's1', used_tokens: 42, updated_seq: 9, totals: {} } };\n"
        "    return { ok: true, status: 200, json: async () => payload };\n"
        "  },\n"
        "  notify: (msg) => notes.push(msg),\n"
        "});\n"
        "hud.target = { threadKey: 'web:t', specialist: 'coder', sessionId: 's1' };\n"
        "await hud.clear('');\n"
        "const stored = hud.bySession.get('s1')?.used_tokens;\n"
        "failNext = true;\n"
        "await hud.clear('eval');\n"
        "process.stdout.write(JSON.stringify({ posts, stored, notes }));"
    )
    assert hud_out["posts"] == [
        {
            "path": "/api/threads/web%3At/control",
            "body": {"action": "clear", "target": "coder"},
        },
        {
            "path": "/api/threads/web%3At/control",
            "body": {"action": "clear", "target": "eval"},
        },
    ]
    assert hud_out["stored"] == 42
    assert hud_out["notes"] and "分身正在运行" in hud_out["notes"][0]


async def test_clear_rejects_plan_need_decision_and_concurrent_locks(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import nika.runtime.clear_ops as clear_ops_mod
    from nika.runtime.compact_ops import _COMPACT_CANCELS

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_locks"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk, "coder")
        nd_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_coder_nd",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="plan pending",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert nd_task.session_id == sid
        await sched._deps.ledger.mark_task_running(nd_task.task_id)
        await sched._deps.ledger.set_task_status(
            nd_task.task_id, TaskStatus.NEED_DECISION
        )
        res_nd = await clear_for_session(
            sched, thread_key=tk, specialist="coder"
        )
        assert res_nd["ok"] is False and res_nd["code"] == "approval_pending"
        await sched._deps.ledger.set_task_status(nd_task.task_id, TaskStatus.DONE)

        # While /compact holds the session lock, /clear backs off cleanly.
        maint_lock = maintenance_lock_for(sid)
        await maint_lock.acquire()
        _COMPACT_CANCELS[sid] = asyncio.Event()
        try:
            res_c = await clear_for_session(
                sched, thread_key=tk, specialist="coder"
            )
            assert res_c["ok"] is False and res_c["code"] == "maintenance_in_progress"
        finally:
            _COMPACT_CANCELS.pop(sid, None)
            maint_lock.release()

        # Two concurrent /clear calls: the second gets maintenance_in_progress.
        entered = asyncio.Event()
        release = asyncio.Event()
        real_execute = clear_ops_mod._execute_clear

        async def _slow_execute(*args: Any, **kwargs: Any) -> dict[str, Any]:
            entered.set()
            await release.wait()
            return await real_execute(*args, **kwargs)

        monkeypatch.setattr(clear_ops_mod, "_execute_clear", _slow_execute)
        first = asyncio.create_task(
            clear_for_session(sched, thread_key=tk, specialist="coder")
        )
        await entered.wait()
        second = await clear_for_session(
            sched, thread_key=tk, specialist="coder"
        )
        assert second["ok"] is False and second["code"] == "maintenance_in_progress"
        release.set()
        first_res = await first
        assert first_res["ok"] is True
        assert not maintenance_lock_for(sid).locked()
    finally:
        await sched.close()
        await storage.close()


async def test_clear_never_steals_lease_from_exiting_cancelled_runner(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Issue 1: DB status=FAILED but cancelled runner coroutine is still unwinding."""
    from nextloop import CandidateRequest, FinishReason, ModelResponse

    started = asyncio.Event()
    exiting = asyncio.Event()
    allow_exit = asyncio.Event()

    class _BlockingProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            started.set()
            await asyncio.Event().wait()
            return ModelResponse(content="unused", finish_reason=FinishReason.STOP)

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(storage, _BlockingProvider(), runtime, packs=_packs())
    )
    tk = "web:clear_cancel_race"
    real_release = sched._release_turn_resources

    async def _held_release(session_id: str, task_id: str) -> None:
        if task_id == coder_task.task_id:
            exiting.set()
            await allow_exit.wait()
        await real_release(session_id, task_id)

    monkeypatch.setattr(sched, "_release_turn_resources", _held_release)
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_m",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="main",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.set_task_status(main_task.task_id, TaskStatus.DONE)
        coder_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_c",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="long running turn",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        sid = coder_task.session_id
        sched._runs.ensure_task(coder_task)
        await asyncio.wait_for(started.wait(), timeout=5)

        # Simulate /stop: DB row becomes FAILED, but coroutine is held in cleanup.
        await sched._deps.ledger.cancel_open_card_tasks_detailed(
            tk, stop_reason="user_stop"
        )
        await sched._runs.cancel_task(coder_task.task_id, session_id=sid)
        await asyncio.wait_for(exiting.wait(), timeout=5)
        db_task = await sched._deps.ledger.get_task(coder_task.task_id)
        assert db_task is not None and db_task.status == TaskStatus.FAILED

        recover_calls: list[str] = []
        real_recover = sched._loop.recover

        async def _spy_recover(s: str, *a: Any, **kw: Any) -> Any:
            recover_calls.append(s)
            return await real_recover(s, *a, **kw)

        monkeypatch.setattr(sched._loop, "recover", _spy_recover)
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is False and res["code"] == "session_busy"
        assert recover_calls == [], "clear must never recover/steal an unwinding runner"
        assert not any(
            e.surface_op == SurfaceOp.EPOCH for e in await storage.store.load_recovery(sid)
        )

        # Now let the cancelled runner exit; message_peer(cancel_task_id, clear_context)
        # must wait for runner exit before clearing + dispatching.
        allow_exit.set()
        await asyncio.sleep(0.05)
        await _seed_done_specialist(sched, tk, "coder", event_suffix="idle")
    finally:
        allow_exit.set()
        await sched.close()
        await storage.close()


async def test_message_peer_clear_waits_for_cancelled_runner_exit(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Issue 1: message_peer(cancel_task_id=T1, clear_context=True) waits for T1 exit."""
    from nextloop import CandidateRequest, FinishReason, ModelResponse

    started = asyncio.Event()
    exiting = asyncio.Event()
    allow_exit = asyncio.Event()
    calls = 0

    class _Provider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await asyncio.Event().wait()
            return ModelResponse(content="fresh ok", finish_reason=FinishReason.STOP)

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(storage, _Provider(), runtime, packs=_packs())
    )
    tk = "web:clear_mp_cancel"
    real_release = sched._release_turn_resources

    async def _held_release(session_id: str, task_id: str) -> None:
        if task_id == coder_task.task_id:
            exiting.set()
            await allow_exit.wait()
        await real_release(session_id, task_id)

    monkeypatch.setattr(sched, "_release_turn_resources", _held_release)
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_m2",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="main",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.set_task_status(main_task.task_id, TaskStatus.DONE)
        coder_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=main_task.task_id,
                origin_event_id="ev_c2",
                origin_call_id="call_c1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="old biased task",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        sid = coder_task.session_id
        sched._runs.ensure_task(coder_task)
        await asyncio.wait_for(started.wait(), timeout=5)

        ident = SessionIdentity(
            session_id=main_task.session_id,
            task_id=main_task.task_id,
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        scoped = runtime.scope(ident, frozenset({"message_peer"}))
        dispatch = asyncio.create_task(
            scoped.execute(
                ToolCall(
                    "tc_cancel_clear",
                    "message_peer",
                    json.dumps(
                        {
                            "specialist": "coder",
                            "cancel_task_id": coder_task.task_id,
                            "clear_context": True,
                            "message": "fresh review",
                        }
                    ),
                ),
                {
                    "specialist": "coder",
                    "cancel_task_id": coder_task.task_id,
                    "clear_context": True,
                    "message": "fresh review",
                },
                session_id=main_task.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
        )
        await asyncio.wait_for(exiting.wait(), timeout=5)
        # While the old runner is still unwinding, clear must NOT have committed.
        await asyncio.sleep(0.05)
        assert not dispatch.done()
        assert not any(
            e.surface_op == SurfaceOp.EPOCH for e in await storage.store.load_recovery(sid)
        )
        allow_exit.set()
        out = await asyncio.wait_for(dispatch, timeout=5)
        assert getattr(out, "is_error", False) is False
        assert "cleared coder context" in str(getattr(out, "content", ""))
        history = await storage.store.load_recovery(sid)
        assert any(e.surface_op == SurfaceOp.EPOCH for e in history)
        assert repair_events(history).interrupted_turns == ()
    finally:
        allow_exit.set()
        await sched.close()
        await storage.close()


async def test_new_turn_waits_for_clear_lock_and_pre_cas_recheck_busy(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Issue 2: new turn must not attach_writer while clear is mid-flight."""
    from nextloop import CandidateRequest, FinishReason, ModelResponse

    import nika.runtime.clear_ops as clear_ops_mod

    class _Provider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            return ModelResponse(content="turn2 ok", finish_reason=FinishReason.STOP)

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, _Provider(), NikaToolRuntime(), packs=_packs())
    )
    tk = "web:clear_turn_race"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk, "coder")

        clear_entered = asyncio.Event()
        allow_clear_commit = asyncio.Event()
        real_execute = clear_ops_mod._execute_clear

        async def _paused_clear(*args: Any, **kwargs: Any) -> dict[str, Any]:
            clear_entered.set()
            await allow_clear_commit.wait()
            return await real_execute(*args, **kwargs)

        monkeypatch.setattr(clear_ops_mod, "_execute_clear", _paused_clear)
        attach_calls: list[int] = []
        real_attach = storage.store.attach_writer

        async def _spy_attach(session_id: str, **kw: Any) -> Any:
            res = await real_attach(session_id, **kw)
            attach_calls.append(res[0])
            return res

        monkeypatch.setattr(storage.store, "attach_writer", _spy_attach)

        clear_task = asyncio.create_task(
            clear_for_session(sched, thread_key=tk, specialist="coder")
        )
        await clear_entered.wait()
        epoch_before = (await storage.store.load_recovery(sid))[-1].seq

        t2 = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_t2",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="new turn arriving mid-clear",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        # Start the turn runner while clear is paused before CAS.
        runner = asyncio.create_task(sched._run_turn(t2, "ev_t2"))
        await asyncio.sleep(0.05)
        assert attach_calls == [], "new turn attached writer while clear lock held!"

        allow_clear_commit.set()
        clear_res = await clear_task
        await asyncio.wait_for(runner, timeout=5)
        # Either clear committed first and turn2 ran cleanly after EPOCH, or clear
        # saw the queued/running T2 and backed off without hijacking its lease.
        history = tuple(await storage.store.load_recovery(sid))
        assert repair_events(history).interrupted_turns == ()
        if clear_res["ok"]:
            epoch_idx = next(
                i for i, e in enumerate(history) if e.surface_op == SurfaceOp.EPOCH
            )
            assert epoch_idx > 0
            assert history[epoch_idx - 1].seq == epoch_before
            assert any(
                e.seq > history[epoch_idx].seq
                and e.event_type == EventType.USER_MESSAGE
                and "new turn arriving mid-clear" in str(e.payload)
                for e in history
            )
        else:
            assert clear_res["code"] == "session_busy"

        # Pre-CAS busy recheck: if a task becomes queued/running right before CAS,
        # clear must abort with session_busy instead of writing EPOCH.
        await _write_events(storage.store, sid, _closed_turn(turn=7))
        real_load_surface = storage.store.load_surface
        injected = False

        async def _enqueue_during_preflight(session_id: str) -> Any:
            nonlocal injected
            surface = await real_load_surface(session_id)
            if not injected:
                injected = True
                t3 = await sched._deps.ledger.create_card_agent_task(
                    ChildTaskSpec(
                        parent_task_id=None,
                        origin_event_id="ev_t3",
                        origin_call_id=None,
                        thread_key=tk,
                        kind=TaskKind.DISPATCH,
                        specialist="coder",
                        depth=0,
                        prompt="queued before cas",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                assert t3.session_id == sid
            return surface

        monkeypatch.setattr(
            storage.store, "load_surface", _enqueue_during_preflight
        )
        res2 = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res2["ok"] is False and res2["code"] == "session_busy"
        assert not any(
            e.turn == 8 and e.surface_op == SurfaceOp.EPOCH
            for e in await storage.store.load_recovery(sid)
        )
    finally:
        await sched.close()
        await storage.close()


async def test_clear_recovers_orphaned_approval_and_unconsumed_inputs(
    tmp_path: Path,
) -> None:
    """Issue 3: orphan approval / INPUT_ACCEPTED from cancelled turns must not brick /clear."""
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_orphans"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk, "coder")

        # 1) Orphaned INPUT_ACCEPTED (turn cancelled before consuming steer/input).
        await _write_events(
            storage.store,
            sid,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    2,
                    0,
                    payload={"input_id": "orphan_in", "content": "STALE_STEER"},
                ),
                NewEvent(EventType.TURN_START, 2, 0),
                NewEvent(EventType.TURN_END, 2, 0, payload={"status": "cancelled"}),
            ],
        )
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is True, res
        history = tuple(await storage.store.load_recovery(sid))
        from nextloop.events.pending import pending_inputs

        assert pending_inputs(history) == ()
        assert len(await storage.store.load_surface(sid)) == 1

        # 2) Orphaned APPROVAL_REQUESTED inside an unclosed turn (task FAILED).
        await _write_events(storage.store, sid, _closed_turn(turn=3))
        spec = ToolSpec(
            name="bash",
            description="run",
            parameters={"type": "object", "properties": {}},
            effect=ToolEffect.NON_IDEMPOTENT,
            approval=ApprovalPolicy(version="1"),
        )
        call = ToolCall(
            call_id="c4",
            name="bash",
            arguments='{"command":"rm -rf /tmp/x"}',
            operation_id="op4",
        )
        req = make_approval_request(
            [
                ValidatedCall(
                    call=call, spec=spec, arguments={"command": "rm -rf /tmp/x"}
                )
            ],
            turn=4,
            step=1,
        )
        assert req is not None
        await _write_events(
            storage.store,
            sid,
            [
                NewEvent(EventType.TURN_START, 4, 0),
                NewEvent(EventType.STEP_START, 4, 1),
                approval_requested_event(req),
            ],
        )
        res2 = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res2["ok"] is True, res2
        from nextloop.events.approval import pending_approval

        history2 = tuple(await storage.store.load_recovery(sid))
        assert pending_approval(history2) is None
        assert repair_events(history2).interrupted_turns == ()
        assert len(await storage.store.load_surface(sid)) == 1
    finally:
        await sched.close()
        await storage.close()


async def test_clear_write_path_skips_full_projection_and_tool_specs(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Issue 4: /clear must not project the full doomed surface or build tool specs."""
    import nika.runtime.clear_ops as clear_ops_mod
    from nika.core.context_meter import CONTEXT_METERS

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_fast_path"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk, "coder")
        for t in range(2, 30):
            await _write_events(storage.store, sid, _closed_turn(turn=t))
        pack = sched._deps.packs[SpecialistId.CODER]
        CONTEXT_METERS.evict(sid)
        prior = await CONTEXT_METERS.snapshot_for(
            storage.store,
            sid,
            specialist="coder",
            context_window=128_000,
            output_reserve=pack.loop_config.output_reserve,
        )
        assert prior["used_tokens"] > 1_000

        def _forbidden(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(
                "write path must not project full history or build tool catalog"
            )

        monkeypatch.setattr(
            clear_ops_mod, "project_events", _forbidden, raising=False
        )
        monkeypatch.setattr(
            clear_ops_mod, "_resident_tool_specs", _forbidden, raising=False
        )
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is True, res
        assert res["before_tokens"] >= prior["used_tokens"] * 0.9
        assert 0 < res["after_tokens"] < res["before_tokens"]
    finally:
        await sched.close()
        await storage.close()


async def test_clear_cleans_orphan_approval_after_stop_on_need_decision(
    tmp_path: Path,
) -> None:
    """eval P1-1: NEED_DECISION task stopped via /stop leaves a closed-turn orphan approval."""
    from nextloop import (
        AgentLoop,
        CandidateRequest,
        FinishReason,
        ModelResponse,
        ToolRegistry,
        TurnContext,
    )
    from nextloop.events.approval import pending_approval

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_nd_stop"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        await _seed_done_specialist(sched, tk, "coder")
        task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_nd",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="needs approval",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        sid = task.session_id
        await sched._deps.ledger.mark_task_running(task.task_id)
        await sched._deps.ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        spec = ToolSpec(
            name="bash",
            description="run",
            parameters={"type": "object", "properties": {}},
            effect=ToolEffect.NON_IDEMPOTENT,
            approval=ApprovalPolicy(version="1"),
        )
        call = ToolCall(
            call_id="c_nd", name="bash", arguments='{"command":"ls"}', operation_id="op_nd"
        )
        req = make_approval_request(
            [ValidatedCall(call=call, spec=spec, arguments={"command": "ls"})],
            turn=2,
            step=1,
        )
        assert req is not None
        await _write_events(
            storage.store,
            sid,
            [
                NewEvent(EventType.TURN_START, 2, 0),
                NewEvent(EventType.STEP_START, 2, 1),
                approval_requested_event(req),
                NewEvent(EventType.STEP_END, 2, 1, payload={"status": "approval_pending"}),
                NewEvent(EventType.TURN_END, 2, 1, payload={"status": "approval_pending"}),
            ],
        )
        stopped = await sched.stop(tk)
        assert stopped is True
        stopped_task = await sched._deps.ledger.get_task(task.task_id)
        assert stopped_task is not None and stopped_task.status == TaskStatus.FAILED
        hist = tuple(await storage.store.load_recovery(sid))
        assert repair_events(hist).interrupted_turns == ()
        assert pending_approval(hist) is not None

        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is True, res
        hist2 = tuple(await storage.store.load_recovery(sid))
        assert pending_approval(hist2) is None
        assert len(await storage.store.load_surface(sid)) == 1

        # Subsequent turn on the same session must not hit "Approval pending; use resume".
        class _P:
            async def complete(
                self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
            ) -> ModelResponse:
                return ModelResponse(content="recovered", finish_reason=FinishReason.STOP)

        from nika.runtime.scheduler import _NoopDeliveryOwner

        outcome = await AgentLoop().run(
            TurnContext(
                session_id=sid,
                input_id="after_stop_clear",
                initial_input="hello after clear",
                config=LoopConfig(system_prompt="coder"),
                provider=_P(),
                store=storage.store,
                tools=ToolRegistry(),
                delivery=_NoopDeliveryOwner(),
            )
        )
        assert outcome.content == "recovered"
    finally:
        await sched.close()
        await storage.close()


async def test_message_peer_clear_context_allows_empty_resident_session(
    tmp_path: Path,
) -> None:
    """P2-1: message_peer(clear_context=True) on a fresh card must dispatch, not fail."""
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider("review done"), runtime, packs=_packs()
        )
    )
    tk = "web:clear_empty_peer"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_m_empty",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="orchestrate",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.set_task_status(main_task.task_id, TaskStatus.DONE)

        # Slash/Web /clear still reports empty_session for a never-started peer.
        slash_res = await clear_for_session(sched, thread_key=tk, specialist="eval")
        assert slash_res["ok"] is False and slash_res["code"] == "empty_session"

        ident = SessionIdentity(
            session_id=main_task.session_id,
            task_id=main_task.task_id,
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        scoped = runtime.scope(ident, frozenset({"message_peer"}))
        out = await scoped.execute(
            ToolCall(
                "tc_empty",
                "message_peer",
                '{"specialist":"eval","message":"blind review","clear_context":true}',
            ),
            {"specialist": "eval", "message": "blind review", "clear_context": True},
            session_id=main_task.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        text = str(getattr(out, "content", ""))
        assert getattr(out, "is_error", False) is False, text
        assert "already empty" in text
        assert "task_id=" in text
        peer_task = await sched._deps.ledger.get_latest_card_agent(tk, "eval")
        assert peer_task is not None
        await sched.drain()
    finally:
        await sched.close()
        await storage.close()


async def test_message_peer_clear_holds_maintenance_lock_until_enqueue(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """P2-2: hold the session maintenance lock from clear commit until child enqueue."""
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider(), runtime, packs=_packs())
    )
    tk = "web:clear_toctou_enqueue"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        await _seed_done_specialist(sched, tk, "coder")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_m_toctou",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="orchestrate",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.set_task_status(main_task.task_id, TaskStatus.DONE)

        cleared_committed = asyncio.Event()
        allow_enqueue = asyncio.Event()
        real_create = sched._deps.ledger.create_card_agent_task

        async def _paused_create(spec: ChildTaskSpec) -> Any:
            if spec.prompt == "zero context review":
                cleared_committed.set()
                await allow_enqueue.wait()
            return await real_create(spec)

        monkeypatch.setattr(
            sched._deps.ledger, "create_card_agent_task", _paused_create
        )
        ident = SessionIdentity(
            session_id=main_task.session_id,
            task_id=main_task.task_id,
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        scoped = runtime.scope(ident, frozenset({"message_peer"}))
        review_call = asyncio.create_task(
            scoped.execute(
                ToolCall(
                    "tc_toctou",
                    "message_peer",
                    '{"specialist":"coder","message":"zero context review","clear_context":true}',
                ),
                {
                    "specialist": "coder",
                    "message": "zero context review",
                    "clear_context": True,
                },
                session_id=main_task.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
        )
        await asyncio.wait_for(cleared_committed.wait(), timeout=5)
        coder_sid = (
            await sched._deps.ledger.get_latest_card_agent(tk, "coder")
        ).session_id  # type: ignore[union-attr]
        seq_after_clear = (await storage.store.load_recovery(coder_sid))[-1].seq
        # EPOCH is committed, review task not yet enqueued. Another /clear must
        # see the maintenance lock still held, and any turn starting on this
        # session must not attach writer until the review task is enqueued.
        competing_clear = await clear_for_session(
            sched, thread_key=tk, specialist="coder"
        )
        assert competing_clear["ok"] is False
        assert competing_clear["code"] == "maintenance_in_progress"
        assert maintenance_lock_for(coder_sid).locked()

        allow_enqueue.set()
        await asyncio.wait_for(review_call, timeout=5)
        assert not maintenance_lock_for(coder_sid).locked()
        tasks = [
            t
            for t in await sched._deps.ledger.list_tasks_for_thread(tk)
            if t.specialist == "coder" and t.prompt == "zero context review"
        ]
        assert len(tasks) == 1 and tasks[0].session_id == coder_sid
        assert (await storage.store.load_recovery(coder_sid))[-1].seq == seq_after_clear
    finally:
        allow_enqueue.set()
        if not review_call.done():
            review_call.cancel()
            await asyncio.gather(review_call, return_exceptions=True)
        await sched.close()
        await storage.close()


async def test_clear_epoch_marks_trigger_and_does_not_increment_hud_compactions(
    tmp_path: Path,
) -> None:
    """P2-3: /clear must not be counted or toasted as a context compaction."""
    from nika.core.context_meter import CONTEXT_METERS

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_hud_count"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk, "coder")
        CONTEXT_METERS.evict(sid)
        before = await CONTEXT_METERS.snapshot_for(
            storage.store,
            sid,
            specialist="coder",
            context_window=128_000,
            output_reserve=4096,
        )
        assert before["totals"]["compactions"] == 0

        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is True
        surface = tuple(await storage.store.load_surface(sid))
        assert surface[0].payload.get("trigger") == "clear"
        assert res["context"]["totals"]["compactions"] == 0

        snap = await CONTEXT_METERS.snapshot_for(
            storage.store,
            sid,
            specialist="coder",
            context_window=128_000,
            output_reserve=4096,
        )
        assert snap["totals"]["compactions"] == 0
    finally:
        await sched.close()
        await storage.close()


async def test_clear_purges_in_memory_actor_inbox_steer(
    tmp_path: Path,
) -> None:
    """R2-P1-1: SessionActor.inbox steer from a cancelled turn must not leak post-clear."""
    from nextloop import CandidateRequest, FinishReason, ModelResponse

    started = asyncio.Event()
    seen_prompts: list[str] = []
    calls = 0

    class _Provider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            nonlocal calls
            calls += 1
            seen_prompts.append("\n".join(m.content for m in request.messages))
            if calls == 1:
                started.set()
                await asyncio.Event().wait()
            return ModelResponse(content="fresh", finish_reason=FinishReason.STOP)

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, _Provider(), NikaToolRuntime(), packs=_packs())
    )
    tk = "web:clear_inbox_leak"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_inbox",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="first turn",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        sid = task.session_id
        sched._runs.ensure_task(task)
        await asyncio.wait_for(started.wait(), timeout=5)
        accepted = await sched._loop.steer(sid, "OLD_STEER_SECRET", input_id="st_secret")
        assert accepted is True
        await sched.stop(tk)
        await sched._runs.wait_exit(task.task_id, timeout_s=5.0)
        actor = sched._loop._actors.get(sid)
        assert actor is not None and actor.inbox, "steer should still sit in actor.inbox"

        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is True, res
        assert actor.inbox == [], "in-memory actor inbox steer survived /clear"

        t2 = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_inbox2",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="second turn after clear",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._run_turn(t2, "ev_inbox2")
        assert len(seen_prompts) >= 2
        assert "OLD_STEER_SECRET" not in seen_prompts[-1]
        assert "second turn after clear" in seen_prompts[-1]
    finally:
        await sched.close()
        await storage.close()


async def test_clear_lock_is_resident_never_popped_while_waiters_queued(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """R2-P1-2: release-then-pop lets a queued turn waiter race the next /clear."""
    import nika.runtime.clear_ops as clear_ops_mod

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_lock_pop_race"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        sid = await _seed_done_specialist(sched, tk, "coder")

        from nika.runtime.clear_ops import clear_resident_session

        # Clear A holds the real session maintenance lock.
        cm = clear_resident_session(sched, thread_key=tk, specialist="coder")
        await cm.__aenter__()

        # Clear B has resolved thread metadata and is about to look up the lock.
        b_ready = asyncio.Event()
        release_b_lookup = asyncio.Event()
        real_agent = sched._deps.ledger.get_latest_card_agent

        async def _paused_agent(t: str, role: str) -> Any:
            res = await real_agent(t, role)
            if not b_ready.is_set():
                b_ready.set()
                await release_b_lookup.wait()
            return res

        monkeypatch.setattr(
            sched._deps.ledger, "get_latest_card_agent", _paused_agent
        )
        b_entered = asyncio.Event()
        allow_b = asyncio.Event()
        overlap = False
        b_active = False
        real_execute = clear_ops_mod._execute_clear

        async def _slow_b(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal overlap, b_active
            b_active = True
            b_entered.set()
            await allow_b.wait()
            b_active = False
            return await real_execute(*args, **kwargs)

        monkeypatch.setattr(clear_ops_mod, "_execute_clear", _slow_b)
        b_task = asyncio.create_task(
            clear_for_session(sched, thread_key=tk, specialist="coder")
        )
        await asyncio.wait_for(b_ready.wait(), timeout=5)

        # Turn waiter W queues on A's lock (critical section inside the lock).
        async def _waiter() -> None:
            nonlocal overlap
            lock = maintenance_lock_for(sid)
            async with lock:
                await asyncio.sleep(0.02)
                if b_active:
                    overlap = True

        w_task = asyncio.create_task(_waiter())
        await asyncio.sleep(0.02)

        # Wake B first, then release A (which schedules W after B).
        release_b_lookup.set()
        await cm.__aexit__(None, None, None)
        await asyncio.wait_for(b_entered.wait(), timeout=5)
        await asyncio.sleep(0.03)
        allow_b.set()
        await b_task
        await asyncio.wait_for(w_task, timeout=5)
        assert not overlap, (
            "turn waiter W woke from popped lock1 and ran concurrently with clear B on lock2"
        )
    finally:
        await sched.close()
        await storage.close()


async def test_precreated_child_not_orphaned_on_cancel_and_replay_is_idempotent(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """R2-P1-3: cancel before ensure_task must not strand a QUEUED child; replay must not re-clear."""
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider(), runtime, packs=_packs())
    )
    tk = "web:clear_precreated_orphan"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        await _seed_done_specialist(sched, tk, "coder")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_m_orph",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="main",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.set_task_status(main_task.task_id, TaskStatus.DONE)
        ident = SessionIdentity(
            session_id=main_task.session_id,
            task_id=main_task.task_id,
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        scoped = runtime.scope(ident, frozenset({"message_peer"}))
        coder_sid = (
            await sched._deps.ledger.get_latest_card_agent(tk, "coder")
        ).session_id  # type: ignore[union-attr]

        # 1) Crash/cancel right after clear+enqueue, before RunQueue.ensure_task.
        orig_emit_task_started = sched._emit_task_started

        async def _boom(*args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError()

        monkeypatch.setattr(sched, "_emit_task_started", _boom)
        with suppress(asyncio.CancelledError):
            await scoped.execute(
                ToolCall(
                    "tc_orph",
                    "message_peer",
                    '{"specialist":"coder","message":"review 1","clear_context":true}',
                ),
                {"specialist": "coder", "message": "review 1", "clear_context": True},
                session_id=main_task.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
        stranded = await sched._deps.ledger.get_active_session_task(coder_sid)
        assert stranded is None, f"precreated child left stranded open: {stranded}"

        # 2) Successful dispatch, then replay same (parent_task_id, origin_call_id):
        # must NOT clear the child's newly produced context.
        monkeypatch.setattr(
            sched, "_emit_task_started", orig_emit_task_started
        )
        runtime.bind_session(ident)
        out1 = await scoped.execute(
            ToolCall(
                "tc_idem",
                "message_peer",
                '{"specialist":"coder","message":"review 2","clear_context":true}',
                operation_id="op_idem",
            ),
            {"specialist": "coder", "message": "review 2", "clear_context": True},
            session_id=main_task.session_id,
            turn=1,
            step=2,
            cancel=asyncio.Event(),
        )
        await sched.drain()
        runtime.bind_session(ident)
        seq_after_child = (await storage.store.load_recovery(coder_sid))[-1].seq
        out2 = await scoped.execute(
            ToolCall(
                "tc_idem",
                "message_peer",
                '{"specialist":"coder","message":"review 2","clear_context":true}',
                operation_id="op_idem",
            ),
            {"specialist": "coder", "message": "review 2", "clear_context": True},
            session_id=main_task.session_id,
            turn=1,
            step=2,
            cancel=asyncio.Event(),
        )
        assert getattr(out1, "is_error", False) is False
        assert getattr(out2, "is_error", False) is False
        assert (await storage.store.load_recovery(coder_sid))[-1].seq == seq_after_child, (
            "idempotent replay of message_peer(clear_context=True) wiped new context"
        )
    finally:
        await sched.close()
        await storage.close()


async def test_clear_normal_path_single_recovery_read_and_single_write_txn(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """R2-P1/P2-4: normal clear must read recovery once and write in one transaction."""
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_io_count"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        await _seed_done_specialist(sched, tk, "coder")
        reads = 0
        writes = 0
        real_load = storage.store.load_recovery
        real_attach = storage.store.attach_writer_checked

        async def _count_load(session_id: str) -> Any:
            nonlocal reads
            reads += 1
            return await real_load(session_id)

        async def _count_attach(*args: Any, **kwargs: Any) -> Any:
            nonlocal writes
            writes += 1
            return await real_attach(*args, **kwargs)

        monkeypatch.setattr(storage.store, "load_recovery", _count_load)
        monkeypatch.setattr(storage.store, "attach_writer_checked", _count_attach)
        res = await clear_for_session(sched, thread_key=tk, specialist="coder")
        assert res["ok"] is True, res
        assert reads == 1, f"expected 1 load_recovery on write path, got {reads}"
        assert writes == 1, f"expected 1 write transaction, got {writes}"
    finally:
        await sched.close()
        await storage.close()


async def test_compact_and_clear_strictly_mutually_exclusive_under_toctou(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """R3-1: /compact and /clear must never enter their critical sections concurrently."""
    from nextloop import CandidateRequest, FinishReason, ModelResponse

    import nika.runtime.clear_ops as clear_ops_mod
    from nika.contracts import ControlAction, ControlActionKind

    compact_model_entered = asyncio.Event()
    allow_compact_model = asyncio.Event()
    active: set[str] = set()
    overlap = False

    class _SlowCompactProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            nonlocal overlap
            active.add("compact")
            if "clear" in active:
                overlap = True
            compact_model_entered.set()
            await allow_compact_model.wait()
            active.discard("compact")
            return ModelResponse(
                content="summary " * 40, finish_reason=FinishReason.STOP
            )

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, _SlowCompactProvider(), NikaToolRuntime(), packs=_packs()
        )
    )
    tk = "web:clear_compact_mutex"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_mx",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="seed",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.set_task_status(task.task_id, TaskStatus.DONE)
        sid = task.session_id
        await _write_events(storage.store, sid, _closed_turn(text_size=12_000))

        real_clear_exec = clear_ops_mod._execute_clear

        async def _tracked_clear(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal overlap
            active.add("clear")
            if "compact" in active:
                overlap = True
            await asyncio.sleep(0.02)
            active.discard("clear")
            return await real_clear_exec(*args, **kwargs)

        monkeypatch.setattr(clear_ops_mod, "_execute_clear", _tracked_clear)

        # 1) Hold /clear's lock across a window, then launch /compact.
        from nika.runtime.clear_ops import clear_resident_session

        async with clear_resident_session(
            sched, thread_key=tk, specialist="coder"
        ):
            compact_res = await sched.apply_control(
                ControlAction(
                    action=ControlActionKind.COMPACT,
                    thread_key=tk,
                    source="web",
                    actor_id="tester",
                    target="coder",
                )
            )
            assert compact_res["ok"] is False
            assert not overlap

        # 2) Hold /compact's lock in flight; /clear must reject, and releasing
        # the compact lock must keep the same resident lock object for waiters.
        await _write_events(storage.store, sid, _closed_turn(turn=3, text_size=12_000))
        compact_task = asyncio.create_task(
            sched.apply_control(
                ControlAction(
                    action=ControlActionKind.COMPACT,
                    thread_key=tk,
                    source="web",
                    actor_id="tester",
                    target="coder",
                )
            )
        )
        await asyncio.wait_for(compact_model_entered.wait(), timeout=5)
        from nika.runtime.compact_ops import maintenance_lock_for

        lock_during_compact = maintenance_lock_for(sid)
        assert lock_during_compact.locked()
        clear_res = await clear_for_session(
            sched, thread_key=tk, specialist="coder"
        )
        assert clear_res["ok"] is False
        assert clear_res["code"] == "maintenance_in_progress"
        assert not overlap
        allow_compact_model.set()
        c_res = await asyncio.wait_for(compact_task, timeout=5)
        assert c_res["ok"] is True, c_res
        assert maintenance_lock_for(sid) is lock_during_compact
    finally:
        allow_compact_model.set()
        await sched.close()
        await storage.close()


async def test_normal_dispatch_cancelled_before_ensure_task_cleans_up_child(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """R3-2: even without clear_context, cancel before ensure_task must not strand child."""
    from contextlib import suppress as _suppress

    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider(), runtime, packs=_packs())
    )
    tk = "web:normal_dispatch_orphan"
    try:
        await sched._deps.ledger.ensure_thread(tk, "web")
        await _seed_done_specialist(sched, tk, "coder")
        main_task = await sched._deps.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_m_norm",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="main",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._deps.ledger.set_task_status(main_task.task_id, TaskStatus.DONE)
        ident = SessionIdentity(
            session_id=main_task.session_id,
            task_id=main_task.task_id,
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        runtime.bind_session(ident)
        scoped = runtime.scope(ident, frozenset({"message_peer"}))
        coder_sid = (
            await sched._deps.ledger.get_latest_card_agent(tk, "coder")
        ).session_id  # type: ignore[union-attr]

        async def _cancelled(*args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError()

        monkeypatch.setattr(sched, "_emit_task_started", _cancelled)
        with _suppress(asyncio.CancelledError):
            await scoped.execute(
                ToolCall(
                    "tc_norm",
                    "message_peer",
                    '{"specialist":"coder","message":"plain dispatch"}',
                ),
                {"specialist": "coder", "message": "plain dispatch"},
                session_id=main_task.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
        stranded = await sched._deps.ledger.get_active_session_task(coder_sid)
        assert stranded is None, f"plain dispatch left stranded QUEUED child: {stranded}"
    finally:
        await sched.close()
        await storage.close()


async def test_maintenance_lock_never_evicted_while_acquire_slow_path_waiter_pending() -> (
    None
):
    """R4: lock.release() -> slow-path acquire() -> waiter count hits 0 -> eviction must not split locks."""
    from nika.runtime.compact_ops import (
        _MAINTENANCE_LOCKS,
        maintenance_lock_for,
        wait_maintenance_idle,
    )

    sid = "sess_evict_window"
    saved = dict(_MAINTENANCE_LOCKS)
    try:
        _MAINTENANCE_LOCKS.clear()
        lock1 = maintenance_lock_for(sid)
        await lock1.acquire()
        # Fill registry to the eviction cap with unrelated idle sessions.
        for i in range(2047):
            maintenance_lock_for(f"sess_filler_{i}")
        assert len(_MAINTENANCE_LOCKS) == 2048

        # 1) Turn waiter W registers and suspends on lock1.
        w_task = asyncio.create_task(wait_maintenance_idle(sid))
        await asyncio.sleep(0)

        # 2) Holder releases lock1: W's future is scheduled, locked()==False.
        lock1.release()
        assert not lock1.locked()

        # 3) /clear C enters acquire() slow path before W resumes: C suspends on
        # lock1's wait queue (not tracked by _MAINTENANCE_WAITERS).
        acquire_coro = lock1.acquire()
        pending_future = acquire_coro.send(None)
        assert isinstance(pending_future, asyncio.Future)

        # 4) W resumes, exits `async with lock1`, and drops _MAINTENANCE_WAITERS to 0.
        await w_task
        assert not lock1.locked()

        # 5) A new session triggers eviction scan: lock1 (with C still pending on
        # its wait queue) must never be evicted and replaced by a second lock.
        lock_after = maintenance_lock_for("sess_trigger_eviction")
        assert maintenance_lock_for(sid) is lock1, (
            "maintenance lock was evicted while an acquire() waiter was still pending"
        )
        assert lock_after is not lock1
        pending_future.cancel()
        acquire_coro.close()
    finally:
        _MAINTENANCE_LOCKS.clear()
        _MAINTENANCE_LOCKS.update(saved)
