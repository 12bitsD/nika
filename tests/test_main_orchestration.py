"""Tests for main orchestration tools: team_ctl, parallel dispatch, receipts."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from nextloop import (
    CandidateRequest,
    EventType,
    FinishReason,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
)

from nika.contracts import (
    IngressEnvelope,
    PeerMessageRequest,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import RecordedFeishuTransport
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.scheduler import NikaScheduler
from nika.runtime.team_ops import (
    TurnTelemetry,
    extract_turn_telemetry,
    format_execution_receipt,
)
from tests.support import (
    REPO_ROOT,
    LocalPocketContractServer,
    build_ledger_store,
    load_integration_packs,
    pocket_http_client,
    register_integration_tools,
)


def test_peer_message_request_renders_structured_brief() -> None:
    plain = PeerMessageRequest(
        specialist=SpecialistId.CODER, message="  fix bug  "
    )
    assert plain.render_prompt() == "fix bug"

    structured = PeerMessageRequest(
        specialist=SpecialistId.CODER,
        message="Fix timeout parser",
        files=("src/cfg.py:12-28", "tests/test_cfg.py"),
        constraints="Keep parse_timeout signature unchanged",
        acceptance="pytest tests/test_cfg.py exits 0",
    )
    rendered = structured.render_prompt()
    assert "Fix timeout parser" in rendered
    assert "[Files]\n- src/cfg.py:12-28\n- tests/test_cfg.py" in rendered
    assert "[Constraints]\nKeep parse_timeout signature unchanged" in rendered
    assert "[Acceptance]\npytest tests/test_cfg.py exits 0" in rendered


async def test_message_peer_replaces_dispatch_task_in_main_catalog(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "mp_cat.db")
    runtime = NikaToolRuntime()
    try:
        packs = load_integration_packs(runtime)
        NikaScheduler(
            SchedulerDeps(
                ledger=storage.ledger,
                store=storage.store,
                provider=None,  # type: ignore[arg-type]
                runtime=runtime,
                packs=packs,
                feishu_transport=RecordedFeishuTransport(),
            )
        )
        names = {spec.name for spec in runtime.catalog()}
        assert "message_peer" in names
        assert "dispatch_task" not in names
        spec = next(s for s in runtime.catalog() if s.name == "message_peer")
        props = spec.parameters["properties"]
        assert "message" in props
        assert "mode" not in props
        assert "goal" not in props
        assert spec.parameters["required"] == ["specialist"]
    finally:
        storage.store.close()
        await storage.ledger.close()


def test_format_execution_receipt_flags_zero_tools_and_bash_errors() -> None:
    empty = TurnTelemetry(
        steps=0,
        tool_counts=(),
        files_touched=(),
        bash_nonzero=False,
        wiki_revs=(),
    )
    assert (
        format_execution_receipt(empty)
        == "[execution_receipt: steps=0 | tools=none | wiki_rev=none]"
    )

    rich = TurnTelemetry(
        steps=4,
        tool_counts=(("read", 2), ("edit", 1), ("bash", 1)),
        files_touched=("src/a.py",),
        bash_nonzero=True,
        wiki_revs=("abc1234",),
    )
    receipt = format_execution_receipt(rich)
    assert "steps=4" in receipt
    assert "tools=read×2,edit×1,bash×1" in receipt
    assert "files=src/a.py" in receipt
    assert "bash_nonzero=true" in receipt
    assert "wiki_rev=abc1234" in receipt


async def test_extract_turn_telemetry_clears_bash_nonzero_after_green_bash(
    tmp_path: Path,
) -> None:
    def _pair(
        step: int, cid: str, cmd: str, out: str, *, err: bool
    ) -> list[NewEvent]:
        outcome = {"kind": "completed", "content": out, "is_error": err}
        return [
            NewEvent(
                EventType.TOOL_CALL,
                1,
                step,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": cid,
                    "name": "bash",
                    "arguments": json.dumps({"command": cmd}),
                },
            ),
            NewEvent(
                EventType.TOOL_RESULT,
                1,
                step,
                surface_op=SurfaceOp.APPEND,
                payload={"call_id": cid, "outcome": outcome},
            ),
        ]

    store = SQLiteEventStore(str(tmp_path / "ev.db"))
    try:
        ev_fail = _pair(
            1, "b1", "git status", "fatal: not a git repo (exit 128)", err=True
        )
        ev_ok = _pair(2, "b2", "pytest -q", "3 passed in 0.01s", err=False)

        ep1, seq1, _ = await store.attach_writer("s_fail", force=True)
        await store.append("s_fail", ep1, seq1 + 1, ev_fail)
        tel_fail = extract_turn_telemetry(await store.load_surface("s_fail"))
        assert tel_fail.bash_nonzero is True
        assert "bash_nonzero=true" in format_execution_receipt(tel_fail)

        ep2, seq2, _ = await store.attach_writer("s_rec", force=True)
        ev_fail_2 = _pair(
            1, "b1", "git status", "fatal: not a git repo (exit 128)", err=True
        )
        await store.append("s_rec", ep2, seq2 + 1, [*ev_fail_2, *ev_ok])
        tel_ok = extract_turn_telemetry(await store.load_surface("s_rec"))
        assert tel_ok.bash_nonzero is False
        assert "bash_nonzero=true" not in format_execution_receipt(tel_ok)
    finally:
        store.close()


class _ParallelDispatchProvider:
    """Proves coder and doc_research overlap in wall-clock time."""

    def __init__(self) -> None:
        self.coder_entered = asyncio.Event()
        self.doc_entered = asyncio.Event()
        self.overlapped = False
        self.main_tool_outputs: list[str] = []
        self.child_prompts: dict[str, str] = {}

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        user_p = next(
            (m.content or "" for m in request.messages if m.role == "user"),
            "",
        )
        if "你是 coder" in sys_p:
            self.child_prompts["coder"] = user_p
            self.coder_entered.set()
            await asyncio.wait_for(self.doc_entered.wait(), timeout=2.0)
            self.overlapped = True
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "c_rep",
                        "report_task",
                        json.dumps({"status": "done", "summary": "coder ok"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if "你是 `doc_research`" in sys_p:
            self.child_prompts["doc_research"] = user_p
            self.doc_entered.set()
            await asyncio.wait_for(self.coder_entered.wait(), timeout=2.0)
            self.overlapped = True
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "d_rep",
                        "report_task",
                        json.dumps({"status": "done", "summary": "doc ok"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if not tool_msgs:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "dp_c",
                        "message_peer",
                        json.dumps(
                            {
                                "specialist": "coder",
                                "message": "Build repro",
                                "files": ["app.py"],
                                "constraints": "Do not change API",
                                "acceptance": "pytest rc=0",
                                "wait": True,
                            }
                        ),
                    ),
                    ToolCall(
                        "dp_d",
                        "message_peer",
                        json.dumps(
                            {
                                "specialist": "doc_research",
                                "message": "Check spec",
                                "wait": True,
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        self.main_tool_outputs = tool_msgs
        return ModelResponse(
            content="both done", finish_reason=FinishReason.STOP
        )


async def test_dispatch_task_parallel_fanout_structured_brief_and_receipts(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    provider = _ParallelDispatchProvider()
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path,
                runtime,
                storage.store,
                storage.ledger,
                client=client,
                isolated_mounts=True,
            )
            packs = load_integration_packs(runtime)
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
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_par",
                        source="web",
                        thread_key="web:par",
                        prompt="run both in parallel",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await sched.drain()
                assert provider.overlapped is True
                assert "[Files]\n- app.py" in provider.child_prompts["coder"]
                assert (
                    "[Constraints]\nDo not change API"
                    in provider.child_prompts["coder"]
                )
                assert any(
                    "[execution_receipt:" in out and "tools=none" in out
                    for out in provider.main_tool_outputs
                )
                thread = await storage.ledger.get_thread("web:par")
                assert thread is not None
                assert thread.focus_specialist == "main"
            finally:
                await sched.close()
    finally:
        await storage.close()


class _TeamCtlAndReceiptProvider:
    """Coder runs real read/edit/bash; main inspects via team_ctl + receipt."""

    def __init__(self, target_file: str) -> None:
        self._target_file = target_file
        self.roster_output = ""
        self.inspect_output = ""
        self.dispatch_output = ""

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        if "你是 coder" in sys_p:
            if len(tool_msgs) == 0:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "c_read",
                            "read",
                            json.dumps({"path": self._target_file}),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            if len(tool_msgs) == 1:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "c_edit",
                            "edit",
                            json.dumps(
                                {
                                    "path": self._target_file,
                                    "old_text": "VALUE = 1",
                                    "new_text": "VALUE = 2",
                                }
                            ),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "c_done",
                        "report_task",
                        json.dumps({"status": "done", "summary": "updated 2"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if len(tool_msgs) == 0:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "m_disp",
                        "message_peer",
                        json.dumps(
                            {
                                "specialist": "coder",
                                "message": "bump VALUE",
                                "wait": True,
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if len(tool_msgs) == 1:
            self.dispatch_output = tool_msgs[0]
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "m_roster",
                        "team_ctl",
                        json.dumps({"action": "roster"}),
                    ),
                    ToolCall(
                        "m_insp",
                        "team_ctl",
                        json.dumps(
                            {
                                "action": "inspect",
                                "specialist": "coder",
                                "last_turns": 2,
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        self.roster_output = tool_msgs[1]
        self.inspect_output = tool_msgs[2]
        return ModelResponse(
            content="verified", finish_reason=FinishReason.STOP
        )


async def test_team_ctl_roster_inspect_and_real_tool_telemetry(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    sample = ws_dir / "sample.py"
    sample.write_text("VALUE = 1\n", encoding="utf-8")
    provider = _TeamCtlAndReceiptProvider(str(sample))
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path,
                runtime,
                storage.store,
                storage.ledger,
                client=client,
                isolated_mounts=True,
            )
            packs = load_integration_packs(runtime)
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
                await sched.ingest(
                    IngressEnvelope(
                        event_id="ev_tc",
                        source="web",
                        thread_key="web:tc",
                        prompt="dispatch and inspect coder",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await sched.drain()
                assert "tools=read×1,edit×1" in provider.dispatch_output
                assert "sample.py" in provider.dispatch_output
                assert "coder: status=done" in provider.roster_output
                assert "eval: idle" in provider.roster_output
                assert "bump VALUE" in provider.inspect_output
                assert "tools=read×1,edit×1" in provider.inspect_output
                coder_agent = await storage.ledger.get_latest_card_agent(
                    "web:tc", "coder"
                )
                assert coder_agent is not None
                events = await storage.store.load_surface(
                    coder_agent.session_id
                )
                tel = extract_turn_telemetry(events)
                assert dict(tel.tool_counts) == {"read": 1, "edit": 1}
            finally:
                await sched.close()
    finally:
        await storage.close()


async def test_team_ctl_rejects_non_main_and_pack_loads_team_ops_skill(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    runtime = NikaToolRuntime()
    srv = LocalPocketContractServer(agent_token="tok")
    try:
        async with pocket_http_client(srv) as client:
            register_integration_tools(
                tmp_path,
                runtime,
                storage.store,
                storage.ledger,
                client=client,
                isolated_mounts=True,
            )
            packs = load_integration_packs(runtime)
            main_pack = packs[SpecialistId.MAIN]
            assert "team_ctl" in main_pack.tools
            assert main_pack.skill_registry is not None
            skill_names = {s.name for s in main_pack.skill_registry.list()}
            assert "team_ops" in skill_names
            assert (REPO_ROOT / "skills" / "team_ops" / "SKILL.md").is_file()

            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=storage.ledger,
                    store=storage.store,
                    provider=_ParallelDispatchProvider(),
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            try:
                coder_ident = SessionIdentity(
                    session_id="s_coder_deny",
                    task_id="t_coder_deny",
                    specialist=SpecialistId.CODER,
                    kind=TaskKind.DISPATCH,
                    depth=0,
                )
                scoped_coder = runtime.scope(
                    coder_ident, frozenset({"team_ctl"})
                )
                res = await scoped_coder.execute(
                    ToolCall("tc_bad", "team_ctl", '{"action":"roster"}'),
                    {"action": "roster"},
                    session_id="s_coder_deny",
                    turn=1,
                    step=1,
                    cancel=asyncio.Event(),
                )
                assert getattr(res, "is_error", False) is True
                assert "Only 'main'" in str(getattr(res, "content", ""))
            finally:
                await sched.close()
    finally:
        await storage.close()


async def test_team_ctl_queue_lists_running_and_waiting_messages(
    tmp_path: Path,
) -> None:
    from nika.storage.ledger_records import ChildTaskSpec

    storage = build_ledger_store(tmp_path / "tc_queue.db")
    runtime = NikaToolRuntime()
    try:
        packs = load_integration_packs(runtime)
        sched = NikaScheduler(
            SchedulerDeps(
                ledger=storage.ledger,
                store=storage.store,
                provider=_ParallelDispatchProvider(),
                runtime=runtime,
                packs=packs,
                feishu_transport=RecordedFeishuTransport(),
            )
        )
        try:
            ledger = storage.ledger
            parents: dict[str, str] = {}
            for tk in ("web:qa", "web:qb"):
                p = await ledger.create_card_agent_task(
                    ChildTaskSpec(
                        parent_task_id=None,
                        origin_event_id=f"ev_p_{tk}",
                        origin_call_id=None,
                        thread_key=tk,
                        kind=TaskKind.INGRESS,
                        specialist="main",
                        depth=0,
                        prompt="main work",
                    )
                )
                parents[tk] = p.task_id
            t1 = await ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=parents["web:qa"],
                    origin_event_id="ev_c1",
                    origin_call_id="m_1",
                    thread_key="web:qa",
                    kind=TaskKind.DISPATCH,
                    specialist="coder",
                    depth=0,
                    prompt="fix export bug",
                )
            )
            await ledger.mark_task_running(t1.task_id)
            await ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=parents["web:qa"],
                    origin_event_id="ev_c2",
                    origin_call_id="m_2",
                    thread_key="web:qa",
                    kind=TaskKind.DISPATCH,
                    specialist="coder",
                    depth=0,
                    prompt="audit retry logic",
                )
            )
            await ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=None,
                    origin_event_id="ev_c3",
                    origin_call_id=None,
                    thread_key="web:qa",
                    kind=TaskKind.INGRESS,
                    specialist="coder",
                    depth=0,
                    prompt="看看日志",
                )
            )
            ident = SessionIdentity(
                session_id="s_main_qa",
                task_id=parents["web:qa"],
                specialist=SpecialistId.MAIN,
                kind=TaskKind.INGRESS,
                depth=0,
            )
            scoped = runtime.scope(ident, frozenset({"team_ctl"}))
            queue_res = await scoped.execute(
                ToolCall(
                    "tc_q",
                    "team_ctl",
                    '{"action":"queue","specialist":"coder"}',
                ),
                {"action": "queue", "specialist": "coder"},
                session_id="s_main_qa",
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
            text = str(getattr(queue_res, "content", ""))
            assert (
                f"#1 [执行中] task_id={t1.task_id} "
                "| main（分身协作 · Web 会话「web:qa」）：fix export bug" in text
            )
            assert "#2 [等待中] task_id=" in text
            assert "| 牢大（本人直聊 · Web 会话「web:qa」）：看看日志" in text
            assert "#3 [等待中] task_id=" in text
            assert (
                "| main（分身协作 · Web 会话「web:qa」）：audit retry logic"
                in text
            )

            roster_res = await scoped.execute(
                ToolCall("tc_r", "team_ctl", '{"action":"roster"}'),
                {"action": "roster"},
                session_id="s_main_qa",
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
            roster_text = str(getattr(roster_res, "content", ""))
            assert "coder:" in roster_text
            assert "排队 2 条" in roster_text
        finally:
            await sched.close()
    finally:
        await storage.close()
