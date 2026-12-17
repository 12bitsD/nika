"""Adversarial backend + Node UI tests for turn-level regenerate (#46)."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx
from nextloop import (
    CandidateRequest,
    EventType,
    FinishReason,
    Message,
    ModelProvider,
    ModelResponse,
    ModelUsage,
    NewEvent,
    SurfaceOp,
    ToolCall,
)
from nextloop.events.codec import message_to_data
from nextloop.events.pending import pending_inputs

from nika.config import ModelEntry
from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.attachments import AttachmentStore, format_attachments_block
from nika.core.history_boundary import _is_clean_prefix
from nika.core.tool_provenance import ProvenanceEventStore
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import RecordedFeishuTransport
from nika.model_routes import ModelRouteStore
from nika.models.models import RoutingModelProvider
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.events import OutputEventBus
from nika.runtime.scheduler import NikaScheduler
from nika.skills.trace_tools import purge_eligible_threads
from nika.storage.db import ChildTaskSpec, NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_client_api import _web_envelope
from tests.support import (
    STATIC_URI as _STATIC,
)
from tests.support import (
    build_ledger_store,
    load_integration_packs,
    run_web_module,
)


@dataclass
class _Stack:
    db_path: Path
    ledger: NikaLedger
    store: ProvenanceEventStore
    attachments: AttachmentStore
    sched: NikaScheduler
    runtime: NikaToolRuntime
    app: Any

    async def close(self) -> None:
        await self.sched.close()
        await self.store.close()
        await self.ledger.close()


class _RecordingProvider(ModelProvider):
    def __init__(self) -> None:
        self.requests: list[CandidateRequest] = []
        self.dispatch_count = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        self.requests.append(request)
        last = next(
            (
                str(m.content or "")
                for m in reversed(request.messages)
                if m.role == "user"
            ),
            "",
        )
        if "请派单查一下" in last and self.dispatch_count == 0:
            self.dispatch_count += 1
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "call_regen_dp",
                        "consult_peer",
                        json.dumps(
                            {
                                "specialist": "coder",
                                "artifact": "子任务核查材料",
                                "question": "子任务核查",
                            }
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if last.startswith("[Task summary]") or "子任务核查" in last:
            return ModelResponse(
                content="子任务结果 OK",
                finish_reason=FinishReason.STOP,
                usage=ModelUsage(input_tokens=12, output_tokens=4),
            )
        return ModelResponse(
            content=f"回复:{last[:40]}",
            finish_reason=FinishReason.STOP,
            usage=ModelUsage(input_tokens=20, output_tokens=6),
        )


async def _make_stack(
    tmp_path: Path,
    provider: ModelProvider | None = None,
    *,
    model_router: RoutingModelProvider | None = None,
) -> _Stack:
    ls = build_ledger_store(tmp_path / "regen.db")
    runtime = NikaToolRuntime()
    attachments = AttachmentStore(tmp_path / "attachments")
    bus = OutputEventBus(ls.ledger)
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ls.ledger,
            store=ls.store,
            provider=provider or _RecordingProvider(),
            runtime=runtime,
            packs={},
            feishu_transport=RecordedFeishuTransport(),
            event_bus=bus,
        )
    )

    from nextloop import Completed, ToolContext, ToolSpec

    async def _dispatch_tool(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        child = await ls.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=cast(Any, ctx).task_id,
                origin_event_id=cast(Any, ctx).task_id,
                origin_call_id=cast(Any, ctx).call_id,
                thread_key=cast(Any, ctx).thread_key,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt=str(args.get("goal", "")),
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched._emit_task_started(child)
        epoch, last_seq, last_turn = await ls.store.attach_writer(
            child.session_id
        )
        turn = last_turn + 1
        await ls.store.append(
            child.session_id,
            epoch,
            last_seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn,
                    0,
                    payload={
                        "input_id": cast(Any, ctx).call_id or child.task_id,
                        "content": child.prompt,
                    },
                ),
                NewEvent(EventType.TURN_START, turn, 0),
                NewEvent(
                    EventType.TURN_END,
                    turn,
                    1,
                    payload={
                        "status": "succeeded",
                        "final_message_id": "fm_dp",
                    },
                ),
            ],
        )
        await bus.emit(
            thread_key=cast(Any, ctx).thread_key,
            task_id=child.task_id,
            session_id=child.session_id,
            specialist="coder",
            kind="agent_report",
            payload={"text": "子任务结果 OK", "report_status": "done"},
        )
        await ls.ledger.set_task_status(child.task_id, TaskStatus.DONE)
        return Completed("子任务结果 OK")

    runtime.register(
        ToolSpec(
            "dispatch_task",
            "dispatch child task",
            {
                "type": "object",
                "properties": {
                    "specialist": {"type": "string"},
                    "goal": {"type": "string"},
                },
                "required": ["specialist", "goal"],
            },
        ),
        _dispatch_tool,
        roles=["main"],
    )
    sched._deps.packs.clear()  # type: ignore[attr-defined]
    sched._deps.packs.update(load_integration_packs(runtime))  # type: ignore[attr-defined]
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            event_bus=bus,
            auth=auth,
            ledger=ls.ledger,
            attachments=attachments,
            scheduler=sched,
            model_router=model_router,
        )
    )
    return _Stack(
        db_path=ls.path,
        ledger=ls.ledger,
        store=ls.store,
        attachments=attachments,
        sched=sched,
        runtime=runtime,
        app=app,
    )


@asynccontextmanager
async def _authed_client(stack: _Stack) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stack.app), base_url="http://test"
    ) as client:
        login = await client.post("/auth/login", json={"password": "pw"})
        client.cookies.set("nika_session", login.cookies["nika_session"])
        yield client


def _ro_snapshot(db_path: Path, tk: str) -> dict[str, list[tuple[Any, ...]]]:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return {
            "threads": conn.execute(
                "SELECT * FROM threads WHERE thread_key = ?", (tk,)
            ).fetchall(),
            "tasks": conn.execute(
                "SELECT * FROM tasks WHERE thread_key = ? ORDER BY rowid",
                (tk,),
            ).fetchall(),
            "output_events": conn.execute(
                "SELECT * FROM output_events WHERE thread_key = ? ORDER BY seq",
                (tk,),
            ).fetchall(),
            "session_events": conn.execute(
                "SELECT * FROM session_events WHERE session_id IN "
                "(SELECT DISTINCT session_id FROM tasks WHERE thread_key = ?) "
                "ORDER BY session_id, seq",
                (tk,),
            ).fetchall(),
        }
    finally:
        conn.close()


def _count_threads(db_path: Path) -> int:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0])
    finally:
        conn.close()


async def _seed_manual_turn(
    stack: _Stack,
    tk: str,
    prompt: str,
    *,
    event_id: str,
    specialist: str = "main",
    session_id: str | None = None,
    dirty: bool = False,
    reply: str = "手动回复",
) -> tuple[str, str]:
    dec = await stack.ledger.accept_ingress(
        IngressEnvelope(
            event_id=event_id,
            source=IngressSource.WEB,
            thread_key=tk,
            prompt=prompt,
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            requested_specialist=specialist,
        )
    )
    assert dec.task is not None
    task = dec.task
    if session_id is not None and task.session_id != session_id:
        # Reuse the same resident session when simulating sequential turns.
        await stack.ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET session_id = ? WHERE task_id = ?",
                (session_id, task.task_id),
            )
        )
    sid = session_id or task.session_id
    await stack.ledger.mark_task_running(task.task_id)
    epoch, last_seq, last_turn = await stack.store.attach_writer(sid)
    turn = last_turn + 1
    events = [
        NewEvent(
            EventType.INPUT_ACCEPTED,
            turn,
            0,
            payload={"input_id": event_id, "content": prompt},
        ),
        NewEvent(EventType.TURN_START, turn, 0),
        NewEvent(EventType.STEP_START, turn, 1),
        NewEvent(
            EventType.USER_MESSAGE,
            turn,
            1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "input_id": event_id,
                "message": message_to_data(
                    Message(role="user", content=prompt)
                ),
            },
        ),
    ]
    if dirty:
        call = ToolCall(
            call_id="call_dirty",
            name="bash",
            arguments='{"command":"ls"}',
            operation_id="op_dirty",
        )
        events.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                turn,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "message": message_to_data(
                        Message(
                            role="assistant", content="", tool_calls=(call,)
                        )
                    )
                },
            )
        )
        events.append(
            NewEvent(
                EventType.TURN_END,
                turn,
                1,
                payload={"status": "interrupted", "final_message_id": ""},
            )
        )
    else:
        events.extend(
            [
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    turn,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": message_to_data(
                            Message(role="assistant", content=reply)
                        )
                    },
                ),
                NewEvent(
                    EventType.FINAL_MESSAGE,
                    turn,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "final_message_id": f"fm_{turn}",
                        "content": reply,
                    },
                ),
                NewEvent(
                    EventType.TURN_END,
                    turn,
                    1,
                    payload={
                        "status": "succeeded",
                        "final_message_id": f"fm_{turn}",
                    },
                ),
            ]
        )
    await stack.store.append(sid, epoch, last_seq + 1, events)
    await stack.ledger.set_task_status(
        task.task_id,
        TaskStatus.INTERRUPTED if dirty else TaskStatus.DONE,
    )
    return task.task_id, sid


async def test_regenerate_turn_k_excludes_k_and_descendants_preserves_parent(
    tmp_path: Path,
) -> None:
    provider = _RecordingProvider()
    stack = await _make_stack(tmp_path, provider)
    tk = "web:regen_parent"
    try:
        async with _authed_client(stack) as client:
            for _idx, text in enumerate(
                ["第一轮问候", "请派单查一下", "第三轮总结"], start=1
            ):
                r = await client.post(
                    f"/api/threads/{tk}/messages", json={"text": text}
                )
                assert r.status_code == 200
                await stack.sched.drain()
            await asyncio.sleep(0.05)

        src_tasks = await stack.ledger.list_tasks_for_thread(tk)
        top = [t for t in src_tasks if t.parent_task_id is None]
        assert len(top) == 3
        assert any(t.kind == TaskKind.CONSULT for t in src_tasks)
        # Also attach a persisted DISPATCH child with output + session rows
        # under T2 so both dispatch and consult descendants are excluded.
        dp_child = await stack.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=top[1].task_id,
                origin_event_id=top[1].task_id,
                origin_call_id="call_dp_manual",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="T2 的 dispatch 子任务",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await stack.sched._emit_task_started(dp_child)
        epoch, last_seq, last_turn = await stack.store.attach_writer(
            dp_child.session_id
        )
        await stack.store.append(
            dp_child.session_id,
            epoch,
            last_seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    last_turn + 1,
                    0,
                    payload={
                        "input_id": "call_dp_manual",
                        "content": dp_child.prompt,
                    },
                ),
                NewEvent(EventType.TURN_START, last_turn + 1, 0),
                NewEvent(
                    EventType.TURN_END,
                    last_turn + 1,
                    1,
                    payload={
                        "status": "succeeded",
                        "final_message_id": "fm_dp",
                    },
                ),
            ],
        )
        await stack.sched._deps.event_bus.emit(  # type: ignore[union-attr]
            thread_key=tk,
            task_id=dp_child.task_id,
            session_id=dp_child.session_id,
            specialist="coder",
            kind="agent_report",
            payload={"text": "dispatch done", "report_status": "done"},
        )
        await stack.ledger.set_task_status(dp_child.task_id, TaskStatus.DONE)
        src_tasks = await stack.ledger.list_tasks_for_thread(tk)
        assert any(t.kind == TaskKind.DISPATCH for t in src_tasks)
        before = _ro_snapshot(stack.db_path, tk)
        calls_before = len(provider.requests)

        async with _authed_client(stack) as client:
            resp = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={"task_id": top[1].task_id, "idempotency_key": "regen-k2"},
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["ok"] is True
            child_tk = data["thread_key"]
            await stack.sched.drain()
            await asyncio.sleep(0.05)

        after = _ro_snapshot(stack.db_path, tk)
        assert before == after, "source thread must remain byte-identical"

        child_tasks = await stack.ledger.list_tasks_for_thread(child_tk)
        child_top = [t for t in child_tasks if t.parent_task_id is None]
        assert len(child_top) == 2
        assert child_top[0].prompt == "第一轮问候"
        assert child_top[1].task_id == data["task_id"]
        assert child_top[1].prompt == "请派单查一下"
        # Old dispatch from excluded T2 and T3 must not leak into the child.
        assert all("第三轮总结" not in t.prompt for t in child_tasks)
        old_dispatch_ids = {
            t.task_id for t in src_tasks if t.kind == TaskKind.DISPATCH
        }
        assert not old_dispatch_ids.intersection(t.task_id for t in child_tasks)
        assert len(provider.requests) > calls_before

        child_sid = child_top[1].session_id
        assert child_sid == child_top[0].session_id
        raw_events = await stack.store.load_surface(child_sid)
        assert _is_clean_prefix(raw_events)
        assert pending_inputs(raw_events) == ()
        uri = f"{stack.db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            tail = conn.execute(
                "SELECT event_type, turn, writer_epoch FROM session_events "
                "WHERE session_id = ? AND event_type = 'turn/end' "
                "ORDER BY seq DESC LIMIT 1",
                (child_sid,),
            ).fetchone()
        finally:
            conn.close()
        assert tail is not None
        assert tail[0] == EventType.TURN_END.value
        assert int(tail[1]) == 2
        assert int(tail[2]) >= 1
    finally:
        await stack.close()


async def test_regenerate_first_turn_empty_prefix_with_attachments(
    tmp_path: Path,
) -> None:
    stack = await _make_stack(tmp_path)
    tk = "web:regen_first_att"
    try:
        img = stack.attachments.save_bytes(
            tk, "shot.png", "image/png", b"\x89PNG\r\n\x1a\nregen-img"
        )
        doc = stack.attachments.save_bytes(
            tk, "spec.txt", "text/plain", b"regen-spec-bytes"
        )
        prompt = "首轮带附件\n\n" + format_attachments_block([img, doc])
        dec = await stack.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_first_att",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt=prompt,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                attachments=(img, doc),
            )
        )
        assert dec.task is not None
        t1 = dec.task
        await stack.ledger.set_task_status(t1.task_id, TaskStatus.DONE)
        parent_img_path = stack.attachments.resolve_path(img)
        parent_doc_path = stack.attachments.resolve_path(doc)

        async with _authed_client(stack) as client:
            resp = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={"task_id": t1.task_id, "idempotency_key": "regen-first"},
            )
            assert resp.status_code == 200, resp.text
            child_tk = resp.json()["thread_key"]
            await stack.sched.drain()

        child_tasks = await stack.ledger.list_tasks_for_thread(child_tk)
        assert len(child_tasks) == 1
        replayed = child_tasks[0].prompt
        assert replayed.count("[Attachments]") == 1
        paths = re.findall(r"path=([^\s)]+)", replayed)
        assert len(paths) == 2
        assert img.local_path not in paths
        assert doc.local_path not in paths
        surface = await stack.store.load_surface(child_tasks[0].session_id)
        user_ev = next(
            e for e in surface if e.event_type == EventType.USER_MESSAGE
        )
        for rel in paths:
            assert rel in user_ev.payload["message"]["content"]
            assert (stack.attachments.root / rel).is_file()

        # Purge the source thread; regenerated first-turn attachments survive.
        await stack.ledger.archive_thread(tk)
        await stack.ledger.mark_thread_dreamed(tk)
        await stack.ledger.mark_thread_exported(tk)
        purged = await purge_eligible_threads(
            stack.ledger, stack.store, stack.attachments
        )
        assert tk in purged
        assert not parent_img_path.exists()
        assert not parent_doc_path.exists()
        surviving = stack.attachments.get_ref(doc.attachment_id)
        assert surviving is not None
        assert (
            stack.attachments.resolve_path(surviving).read_bytes()
            == b"regen-spec-bytes"
        )
    finally:
        await stack.close()


async def test_regenerate_after_interrupted_dirty_turn(
    tmp_path: Path,
) -> None:
    stack = await _make_stack(tmp_path)
    tk = "web:regen_dirty"
    try:
        t1, sid1 = await _seed_manual_turn(
            stack, tk, "干净首轮", event_id="ev_d1", reply="ok1"
        )
        await _seed_manual_turn(
            stack,
            tk,
            "中断脏轮",
            event_id="ev_d2",
            session_id=sid1,
            dirty=True,
        )
        t3, _sid3 = await _seed_manual_turn(
            stack,
            tk,
            "第三轮",
            event_id="ev_d3",
            specialist="coder",
            reply="ok3",
        )
        async with _authed_client(stack) as client:
            resp = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={"task_id": t3, "idempotency_key": "regen-dirty"},
            )
            assert resp.status_code == 200, resp.text
            child_tk = resp.json()["thread_key"]
            await stack.sched.drain()

        child_tasks = await stack.ledger.list_tasks_for_thread(child_tk)
        prompts = [t.prompt for t in child_tasks]
        # Dirty T2 is excluded from BOTH UI tasks and model session_events.
        assert prompts == ["干净首轮", "第三轮"]
        main_sid = child_tasks[0].session_id
        main_events = await stack.store.load_surface(main_sid)
        assert _is_clean_prefix(main_events)
        assert all(
            "中断脏轮" not in json.dumps(e.payload, ensure_ascii=False)
            for e in main_events
        )

        # Regenerating right after a dirty FIRST turn has no clean prefix -> 422.
        bad_tk = "web:regen_dirty_first"
        _td1, dsid = await _seed_manual_turn(
            stack, bad_tk, "首轮即脏", event_id="ev_bd1", dirty=True
        )
        td2, _ = await _seed_manual_turn(
            stack, bad_tk, "第二轮", event_id="ev_bd2", session_id=dsid
        )
        before_count = _count_threads(stack.db_path)
        async with _authed_client(stack) as client:
            bad = await client.post(
                f"/api/threads/{bad_tk}/regenerate",
                json={"task_id": td2, "idempotency_key": "regen-bad-dirty"},
            )
            assert bad.status_code == 422
            assert bad.json()["error"] == "no_clean_fork_boundary"
        assert _count_threads(stack.db_path) == before_count
        assert t1 != t3
    finally:
        await stack.close()


async def test_regenerate_with_model_bypasses_global_route_override(
    tmp_path: Path,
) -> None:
    hits: dict[str, list[str]] = {"fast": [], "pro": []}

    class _AliasProvider(ModelProvider):
        def __init__(self, tag: str) -> None:
            self.tag = tag

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            last = next(
                (
                    str(m.content or "")
                    for m in reversed(request.messages)
                    if m.role == "user"
                ),
                "",
            )
            hits[self.tag].append(last)
            return ModelResponse(
                content=f"from-{self.tag}",
                finish_reason=FinishReason.STOP,
            )

    routes_path = tmp_path / "model_routes.toml"
    route_store = ModelRouteStore(routes_path)
    route_store.set("main", "fast")
    raw_before = routes_path.read_bytes()
    mtime_before = routes_path.stat().st_mtime_ns

    fast_m = ModelEntry(alias="fast", provider="p", model_id="m-fast")
    pro_m = ModelEntry(alias="pro", provider="p", model_id="m-pro")
    router = RoutingModelProvider(
        models={"fast": fast_m, "pro": pro_m},
        backends={"fast": _AliasProvider("fast"), "pro": _AliasProvider("pro")},
        route_store=route_store,
        model_alias="fast",
    )
    stack = await _make_stack(tmp_path, router, model_router=router)
    tk = "web:regen_model_pin"
    try:
        async with _authed_client(stack) as client:
            r1 = await client.post(
                f"/api/threads/{tk}/messages", json={"text": "原始提问"}
            )
            t1 = r1.json()["task_id"]
            await stack.sched.drain()
            assert len(hits["fast"]) == 1
            assert hits["fast"][0].endswith("原始提问")
            assert hits["pro"] == []

            resp = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={
                    "task_id": t1,
                    "model": "pro",
                    "idempotency_key": "regen-pin-pro",
                },
            )
            assert resp.status_code == 200, resp.text
            await stack.sched.drain()

        assert len(hits["pro"]) == 1
        assert hits["pro"][0].endswith("原始提问")
        assert len(hits["fast"]) == 1
        assert routes_path.read_bytes() == raw_before
        assert routes_path.stat().st_mtime_ns == mtime_before
        concurrent = router.for_specialist("main", "fast")
        assert concurrent.current_alias() == "fast"
        assert stack.sched._turn_model_overrides == {}
    finally:
        await stack.close()


async def test_regenerate_invalid_model_and_anchor_guards(
    tmp_path: Path,
) -> None:
    fast_m = ModelEntry(alias="fast", provider="p", model_id="m-fast")
    gone_m = ModelEntry(alias="gone", provider="p", model_id="m-gone")

    class _OkProvider(ModelProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)

    router = RoutingModelProvider(
        models={"fast": fast_m, "gone": gone_m},
        backends={"fast": _OkProvider(), "gone": _OkProvider()},
        model_alias="fast",
    )
    stack = await _make_stack(tmp_path, router, model_router=router)
    tk = "web:regen_guards"
    try:
        await router.remove_model("gone")
        t1, _ = await _seed_manual_turn(stack, tk, "守卫测试", event_id="ev_g1")
        child = await stack.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=t1,
                origin_event_id=t1,
                origin_call_id="call_sub",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="子卡片",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await stack.ledger.set_task_status(child.task_id, TaskStatus.DONE)
        before = _count_threads(stack.db_path)
        async with _authed_client(stack) as client:
            url = f"/api/threads/{tk}/regenerate"
            for bad_model in ("missing", "gone"):
                r = await client.post(
                    url,
                    json={
                        "task_id": t1,
                        "model": bad_model,
                        "idempotency_key": f"bad-{bad_model}",
                    },
                )
                assert r.status_code == 400
            # Sub-card anchor -> 422.
            r_sub = await client.post(
                url,
                json={"task_id": child.task_id, "idempotency_key": "sub"},
            )
            assert r_sub.status_code == 422
            # Missing task -> 404.
            r_404 = await client.post(
                url, json={"task_id": "task_nope", "idempotency_key": "nf"}
            )
            assert r_404.status_code == 404
            # need_decision / running -> 409 (seed open tasks legally).
            nd_dec = await stack.ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_g_nd",
                    source=IngressSource.WEB,
                    thread_key=tk,
                    prompt="待确认任务",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert nd_dec.task is not None
            assert await stack.ledger.set_task_status(
                nd_dec.task.task_id, TaskStatus.NEED_DECISION
            )
            r_nd = await client.post(
                url,
                json={"task_id": nd_dec.task.task_id, "idempotency_key": "nd"},
            )
            assert r_nd.status_code == 409
            run_dec = await stack.ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_g_run",
                    source=IngressSource.WEB,
                    thread_key=tk,
                    prompt="运行中任务",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert run_dec.task is not None
            assert await stack.ledger.mark_task_running(run_dec.task.task_id)
            r_run = await client.post(
                url,
                json={
                    "task_id": run_dec.task.task_id,
                    "idempotency_key": "run",
                },
            )
            assert r_run.status_code == 409
        assert _count_threads(stack.db_path) == before

        unauth = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=stack.app), base_url="http://test"
        )
        async with unauth:
            r_auth = await unauth.post(
                f"/api/threads/{tk}/regenerate",
                json={"task_id": t1, "idempotency_key": "unauth"},
            )
            assert r_auth.status_code == 401
    finally:
        await stack.close()


async def test_regenerate_idempotency_binds_model_and_anchor(
    tmp_path: Path,
) -> None:
    calls = {"fast": 0, "pro": 0}
    entered = asyncio.Event()
    release = asyncio.Event()

    class _GatedProvider(ModelProvider):
        def __init__(self, tag: str) -> None:
            self.tag = tag

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt
            calls[self.tag] += 1
            if self.tag == "pro":
                entered.set()
                await asyncio.wait_for(release.wait(), timeout=5)
            return ModelResponse(
                content=f"ok-{self.tag}", finish_reason=FinishReason.STOP
            )

    fast_m = ModelEntry(alias="fast", provider="p", model_id="m-fast")
    pro_m = ModelEntry(alias="pro", provider="p", model_id="m-pro")
    router = RoutingModelProvider(
        models={"fast": fast_m, "pro": pro_m},
        backends={"fast": _GatedProvider("fast"), "pro": _GatedProvider("pro")},
        model_alias="fast",
    )
    stack = await _make_stack(tmp_path, router, model_router=router)
    tk = "web:regen_idem"
    try:
        t1, _ = await _seed_manual_turn(stack, tk, "幂等首轮", event_id="ev_i1")
        t2, _ = await _seed_manual_turn(stack, tk, "幂等二轮", event_id="ev_i2")
        before = _count_threads(stack.db_path)
        async with _authed_client(stack) as client:
            url = f"/api/threads/{tk}/regenerate"
            reqs = [
                client.post(
                    url,
                    json={
                        "task_id": t2,
                        "model": "pro",
                        "idempotency_key": "same-regen-key",
                    },
                )
                for _ in range(5)
            ]
            responses = await asyncio.gather(*reqs)
            assert all(r.status_code == 200 for r in responses)
            bodies = [r.json() for r in responses]
            assert len({b["thread_key"] for b in bodies}) == 1
            assert len({b["task_id"] for b in bodies}) == 1
            assert sum(1 for b in bodies if not b["reused"]) == 1
            await asyncio.wait_for(entered.wait(), timeout=5)
            release.set()
            await stack.sched.drain()

            # Same key with a different model -> 400 conflict.
            diff_model = await client.post(
                url,
                json={
                    "task_id": t2,
                    "model": "fast",
                    "idempotency_key": "same-regen-key",
                },
            )
            assert diff_model.status_code == 400
            assert diff_model.json()["error"] == "idempotency_key_conflict"

            # Same key with a different anchor -> 400 conflict.
            diff_anchor = await client.post(
                url,
                json={
                    "task_id": t1,
                    "model": "pro",
                    "idempotency_key": "same-regen-key",
                },
            )
            assert diff_anchor.status_code == 400
            assert diff_anchor.json()["error"] == "idempotency_key_conflict"

        assert _count_threads(stack.db_path) == before + 1
        assert calls["pro"] == 1
        assert calls["fast"] == 0
    finally:
        release.set()
        await stack.close()


def test_ui_copy_raw_markdown_fallback_and_actions_guard() -> None:
    raw_md = (
        "开头\n\n```js\nconst a = 1;\n```\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "<img src=x onerror=window.__xss=1>\n\n```unclosed"
    )
    long_prompt = "完整原文-" + ("长" * 2500)
    out = run_web_module(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const copied = [];\n"
        "let fetchedPrompts = 0;\n"
        "let regenCalls = [];\n"
        "let releaseRegen;\n"
        "const regenGate = new Promise((r) => { releaseRegen = r; });\n"
        "Object.defineProperty(globalThis, 'navigator', { value: { clipboard: { writeText: async (t) => { copied.push(t); } } }, configurable: true });\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onFetchTaskPrompt: async (tid) => { fetchedPrompts += 1; return "
        + json.dumps(long_prompt)
        + "; },\n"
        "  onRegenerate: (tid, model) => { regenCalls.push([tid, model]); return regenGate; },\n"
        "});\n"
        "feed.applyHistory([\n"
        "  { task_id: 't1', session_id: 's1', kind: 'ingress', specialist: 'main', prompt: '短问题', status: 'done' },\n"
        "  { task_id: 't_dec', session_id: 's1', kind: 'ingress', specialist: 'main', prompt: '[Decision from task_x]', status: 'done' },\n"
        "  { task_id: 't_dp', session_id: 's2', kind: 'dispatch', specialist: 'coder', prompt: '子任务', status: 'done' },\n"
        "], [\n"
        "  { seq: 1, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'text_delta', payload: { delta: '步骤一输出', step: 1 } },\n"
        "  { seq: 2, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'final', payload: { text: '中间答复' } },\n"
        "  { seq: 3, task_id: 't_dec', session_id: 's1', specialist: 'main', kind: 'final', payload: { text: "
        + json.dumps(raw_md)
        + " } },\n"
        "  { seq: 4, task_id: 't_dp', session_id: 's2', specialist: 'coder', kind: 'agent_report', payload: { text: '子回复' } },\n"
        "]);\n"
        "const view = feed.turns.get('t1');\n"
        "const sub = feed.turns.get('t_dp');\n"
        "const userCopy = view.root.querySelector('.turn-copy-user-btn');\n"
        "const mdCopy = view.root.querySelector('.turn-copy-btn');\n"
        "userCopy.onclick({ stopPropagation() {} });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "mdCopy.onclick({ stopPropagation() {} });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const regenBtn = view.root.querySelector('.turn-regen-btn');\n"
        "const span = fakeDoc.createElement('span');\n"
        "regenBtn.appendChild(span);\n"
        "regenBtn.onclick({ stopPropagation() {}, target: span });\n"
        "regenBtn.onclick({ stopPropagation() {}, target: span });\n"
        "const busyDisabled = regenBtn.disabled;\n"
        "releaseRegen();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  copied, fetchedPrompts, regenCalls, busyDisabled,\n"
        "  subHasActions: Boolean(sub.root.querySelector('.turn-actions')),\n"
        "  mergedSameView: feed.turns.get('t_dec') === view,\n"
        "}));"
    )
    assert out["copied"] == ["短问题", raw_md]
    assert out["fetchedPrompts"] == 0
    assert out["regenCalls"] == [["t1", ""]]
    assert out["busyDisabled"] is True
    assert out["subHasActions"] is False
    assert out["mergedSameView"] is True

    # Truncated user prompt fetches detail; HTTP fallback works without clipboard.
    out2 = run_web_module(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let copiedFallback = '';\n"
        "Object.defineProperty(globalThis, 'navigator', { value: { clipboard: undefined }, configurable: true });\n"
        "fakeDoc.body = fakeDoc.createElement('body');\n"
        "fakeDoc.execCommand = (cmd) => { if (cmd === 'copy') { copiedFallback = 'exec-ok'; } return true; };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onFetchTaskPrompt: async () => " + json.dumps(long_prompt) + ",\n"
        "});\n"
        "feed.applyHistory([\n"
        "  { task_id: 't_long', session_id: 's1', kind: 'ingress', specialist: 'main', prompt: '截断预览…', prompt_truncated: true, status: 'done' },\n"
        "], [\n"
        "  { seq: 1, task_id: 't_long', session_id: 's1', specialist: 'main', kind: 'final', payload: { text: 'ok' } },\n"
        "]);\n"
        "const view = feed.turns.get('t_long');\n"
        "let captured = '';\n"
        "const origCreate = fakeDoc.createElement;\n"
        "fakeDoc.createElement = (tag) => {\n"
        "  const el = origCreate(tag);\n"
        "  if (tag === 'textarea') { el.select = () => { captured = el.value; }; }\n"
        "  return el;\n"
        "};\n"
        "view.root.querySelector('.turn-copy-user-btn').onclick({ stopPropagation() {} });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({ captured, copiedFallback }));"
    )
    assert out2["captured"] == long_prompt
    assert out2["copiedFallback"] == "exec-ok"


def test_ui_model_menu_xss_safe_and_navigator_regenerate() -> None:
    out = run_web_module(
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const picked = [];\n"
        "const docListeners = {};\n"
        "fakeDoc.addEventListener = (t, fn) => { docListeners[t] = fn; };\n"
        "fakeDoc.removeEventListener = (t, fn) => { if (docListeners[t] === fn) delete docListeners[t]; };\n"
        "const view = new TurnView(fakeDoc, 't_m', 'main');\n"
        "view.onFetchModels = async () => [\n"
        "  { alias: 'fast', model_id: 'm-fast' },\n"
        "  { alias: '<img src=x onerror=window.__xss=1>', model_id: 'evil' },\n"
        "];\n"
        "view.onRegenerate = async (tid, model) => { picked.push([tid, model]); };\n"
        "view.addUserLine('hi');\n"
        "view.settle({ text: 'ok', terminal: true, finalized: true });\n"
        "const modelBtn = view.root.querySelector('.turn-model-btn');\n"
        "modelBtn.onclick({ stopPropagation() {} });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const items = view.root.querySelectorAll('.turn-model-item');\n"
        "const loadingLeft = view.root.querySelectorAll('.turn-model-menu .turn-model-empty').length;\n"
        "const evilHtml = items[1].innerHTML;\n"
        "docListeners.keydown({ key: 'Escape' });\n"
        "const closedOnEsc = view.modelMenuEl === null;\n"
        "modelBtn.onclick({ stopPropagation() {} });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const first = view.root.querySelectorAll('.turn-model-item')[0];\n"
        "const nested = fakeDoc.createElement('span');\n"
        "first.appendChild(nested);\n"
        "first.onclick({ stopPropagation() {}, target: nested });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const notices = [];\n"
        "let navigated = '';\n"
        "let refreshed = 0;\n"
        "let postedBody = null;\n"
        "const model = new ThreadListModel();\n"
        "const nav = new ThreadNavigator('web:src', {\n"
        "  doc: fakeDoc, model,\n"
        "  feed: { appendSystem: (m) => notices.push(m), turns: new Map(), activeTasks: new Set() },\n"
        "  api: async (url, opt) => {\n"
        "    if (opt && opt.body) { postedBody = JSON.parse(opt.body); }\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, thread_key: 'web:regen_child', task_id: 'task_new', title: 'src (分支)' }) };\n"
        "  },\n"
        "  sidebar: { renderContainer() {} },\n"
        "  refresh: async () => { refreshed += 1; },\n"
        "});\n"
        "nav.navigate = (tk) => { navigated = tk; };\n"
        "nav.refresh = async () => { refreshed += 1; };\n"
        "await nav.regenerateTurn('web:src', 't_m', 'fast');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  picked, evilHtml, closedOnEsc, navigated, refreshed, postedBody, loadingLeft,\n"
        "  hasChild: model.byKey.has('web:regen_child'),\n"
        "}));"
    )
    assert out["picked"] == [["t_m", "fast"]]
    assert "<img" not in out["evilHtml"]
    assert out["closedOnEsc"] is True
    assert out["loadingLeft"] == 0
    assert out["navigated"] == "web:regen_child"
    assert out["refreshed"] == 1
    assert out["hasChild"] is True
    assert out["postedBody"]["task_id"] == "t_m"
    assert out["postedBody"]["model"] == "fast"
    assert out["postedBody"]["idempotency_key"]


async def test_regenerate_preserves_post_settle_handoff_child(
    tmp_path: Path,
) -> None:
    """T1(main) -> handoff H1(coder) -> T2(coder): regenerating T2 keeps H1."""

    class _HandoffProvider(ModelProvider):
        def __init__(self) -> None:
            self.coder_prompts: list[str] = []

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            last = next(
                (
                    str(m.content or "")
                    for m in reversed(request.messages)
                    if m.role == "user"
                ),
                "",
            )
            if last.rstrip().endswith("帮我出个方案"):
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "call_handoff_1",
                            "report_task",
                            json.dumps(
                                {
                                    "status": "handoff",
                                    "target": "coder",
                                    "summary": "请 coder 细化方案",
                                }
                            ),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            if "[Handoff from" in last or "按刚才方案改" in last:
                self.coder_prompts.append(last)
                tag = (
                    "coder 方案 v1 已就绪"
                    if "[Handoff from" in last
                    else "coder 按方案修改完成"
                )
                return ModelResponse(
                    content=tag, finish_reason=FinishReason.STOP
                )
            return ModelResponse(
                content="main done", finish_reason=FinishReason.STOP
            )

    provider = _HandoffProvider()
    stack = await _make_stack(tmp_path, provider)
    tk = "web:regen_handoff_tail"
    try:
        async with _authed_client(stack) as client:
            await client.post(
                f"/api/threads/{tk}/messages", json={"text": "帮我出个方案"}
            )
            await stack.sched.drain()
            await asyncio.sleep(0.05)
            r2 = await client.post(
                f"/api/threads/{tk}/messages", json={"text": "按刚才方案改"}
            )
            assert r2.status_code == 200
            t2_id = r2.json()["task_id"]
            await stack.sched.drain()
            await asyncio.sleep(0.05)

            src_tasks = await stack.ledger.list_tasks_for_thread(tk)
            t1 = next(t for t in src_tasks if t.parent_task_id is None)
            h1 = await stack.ledger.get_handoff_child(t1.task_id)
            assert h1 is not None and h1.status == TaskStatus.DONE
            assert h1.updated_at >= t1.updated_at
            t2 = await stack.ledger.get_task(t2_id)
            assert t2 is not None and t2.created_at >= h1.updated_at
            coder_sid = h1.session_id
            assert t2.session_id == coder_sid

            resp = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={"task_id": t2_id, "idempotency_key": "regen-handoff-t2"},
            )
            assert resp.status_code == 200, resp.text
            child_tk = resp.json()["thread_key"]
            await stack.sched.drain()
            await asyncio.sleep(0.05)

        child_tasks = await stack.ledger.list_tasks_for_thread(child_tk)
        assert len(child_tasks) == 3
        child_t1, child_h1, child_t2 = child_tasks
        assert child_t1.specialist == "main"
        assert child_h1.parent_task_id == child_t1.task_id
        assert child_h1.specialist == "coder"
        assert "[Handoff from main" in child_h1.prompt
        assert child_t2.prompt == "按刚才方案改"
        assert child_t2.session_id == child_h1.session_id
        assert child_t2.session_id != coder_sid

        coder_events = await stack.store.load_surface(child_h1.session_id)
        assert _is_clean_prefix(coder_events)
        dumped = json.dumps(
            [e.payload for e in coder_events], ensure_ascii=False
        )
        assert "coder 方案 v1 已就绪" in dumped
        assert "coder 按方案修改完成" in dumped
        # UI tasks on cloned coder session == matched INPUT_ACCEPTED turns.
        accepted_turns = [
            e.turn
            for e in coder_events
            if e.event_type == EventType.INPUT_ACCEPTED
        ]
        assert accepted_turns == [1, 2]
    finally:
        await stack.close()


async def test_clean_session_task_ids_keeps_handoff_alongside_direct_turn(
    tmp_path: Path,
) -> None:
    """Resident coder session with H1(handoff) + T2(direct) keeps both."""
    from nika.runtime.fork_ops import _clean_session_task_ids, prepare_fork

    stack = await _make_stack(tmp_path)
    tk = "web:regen_handoff_mixed"
    try:
        from nextloop import utc_now

        t1_id, _ = await _seed_manual_turn(
            stack, tk, "先让 main 转交", event_id="ev_mix_t1"
        )
        await asyncio.sleep(0.005)
        t1 = await stack.ledger.get_task(t1_id)
        assert t1 is not None
        await stack.ledger._run_write(
            lambda conn: stack.ledger._insert_handoff_child_locked(
                t1, utc_now()
            )
        )
        h1 = await stack.ledger.get_handoff_child(t1.task_id)
        assert h1 is not None
        assert h1.origin_call_id == f"handoff_{t1.task_id}"
        assert h1.origin_event_id == "ev_mix_t1"
        await stack.ledger.set_task_status(t1.task_id, TaskStatus.DONE)

        # Seed coder session turn 1 = H1 (input_id == origin_event_id).
        await stack.ledger.mark_task_running(h1.task_id)
        c_sid = h1.session_id
        epoch, last_seq, _ = await stack.store.attach_writer(c_sid)
        await stack.store.append(
            c_sid,
            epoch,
            last_seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    1,
                    0,
                    payload={
                        "input_id": h1.origin_event_id,
                        "content": h1.prompt,
                    },
                ),
                NewEvent(EventType.TURN_START, 1, 0),
                NewEvent(EventType.STEP_START, 1, 1),
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": h1.origin_event_id,
                        "message": message_to_data(
                            Message(role="user", content=h1.prompt)
                        ),
                    },
                ),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": message_to_data(
                            Message(role="assistant", content="H1 方案")
                        )
                    },
                ),
                NewEvent(
                    EventType.TURN_END,
                    1,
                    1,
                    payload={
                        "status": "succeeded",
                        "final_message_id": "fm_h1",
                    },
                ),
            ],
        )
        await stack.ledger.set_task_status(h1.task_id, TaskStatus.DONE)
        await asyncio.sleep(0.005)

        # Direct T2 on the SAME coder resident session (turn 2), then T3.
        t2_id, _ = await _seed_manual_turn(
            stack,
            tk,
            "直接问 coder 第二轮",
            event_id="ev_mix_t2",
            specialist="coder",
            session_id=c_sid,
            reply="T2 答复",
        )
        t3_id, _ = await _seed_manual_turn(
            stack,
            tk,
            "直接问 coder 第三轮",
            event_id="ev_mix_t3",
            specialist="coder",
            session_id=c_sid,
            reply="T3 答复",
        )
        await asyncio.sleep(0.005)
        t2 = await stack.ledger.get_task(t2_id)
        assert t2 is not None and t2.session_id == c_sid

        uri = f"{stack.db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM session_events WHERE session_id = ? "
                "ORDER BY seq ASC",
                (c_sid,),
            ).fetchall()
            h1_row = conn.execute(
                "SELECT rowid, * FROM tasks WHERE task_id = ?", (h1.task_id,)
            ).fetchone()
            t2_row = conn.execute(
                "SELECT rowid, * FROM tasks WHERE task_id = ?", (t2_id,)
            ).fetchone()
        finally:
            conn.close()
        prefix = [
            r
            for r in rows
            if int(r["turn"]) <= 2
            and r["event_type"] != EventType.TURN_END.value
            or int(r["turn"]) < 2
        ]
        clean_ids = _clean_session_task_ids(rows, prefix, [h1_row, t2_row])
        assert clean_ids == {h1.task_id, t2_id}

        plan = await asyncio.to_thread(
            prepare_fork,
            stack.db_path,
            tk,
            anchor_task_id=t3_id,
            exclude_anchor=True,
        )
        kept_prompts = [r.prompt for r in plan.task_rows]
        assert any("[Handoff from" in p for p in kept_prompts)
        assert "直接问 coder 第二轮" in kept_prompts
        assert "直接问 coder 第三轮" not in kept_prompts
    finally:
        await stack.close()


async def test_regenerate_multiline_transcript_and_body_att_id_isolation(
    tmp_path: Path,
) -> None:
    stack = await _make_stack(tmp_path)
    tk = "web:regen_multiline_att"
    other_tk = "web:other_thread_att"
    try:
        audio = stack.attachments.save_bytes(
            tk, "voice.mp3", "audio/mpeg", b"fake-mp3-bytes"
        )
        audio = (
            stack.attachments.update_transcript(
                audio.attachment_id, "转写第一行\n转写第二行\n转写第三行"
            )
            or audio
        )
        keep = stack.attachments.save_bytes(
            tk, "notes.txt", "text/plain", b"notes-body"
        )
        expired = stack.attachments.save_bytes(
            tk, "old.txt", "text/plain", b"will-be-deleted"
        )
        (stack.attachments.root / expired.local_path).unlink()
        (stack.attachments.root / f"{expired.local_path}.meta.json").unlink(
            missing_ok=True
        )
        stack.attachments._index.pop(expired.attachment_id, None)
        other = stack.attachments.save_bytes(
            other_tk, "secret.txt", "text/plain", b"other-thread-secret"
        )

        prompt = (
            f"正文引用别的会话附件 {other.attachment_id} 不应被克隆\n\n"
            + format_attachments_block([audio, expired, keep])
        )
        t1, _ = await _seed_manual_turn(
            stack, tk, prompt, event_id="ev_multi_att"
        )
        async with _authed_client(stack) as client:
            resp = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={"task_id": t1, "idempotency_key": "regen-multi-att"},
            )
            assert resp.status_code == 200, resp.text
            child_tk = resp.json()["thread_key"]
            await stack.sched.drain()

        child_tasks = await stack.ledger.list_tasks_for_thread(child_tk)
        assert len(child_tasks) == 1
        replayed = child_tasks[0].prompt
        assert replayed.count("[Attachments]") == 1
        body, block = replayed.split("\n\n[Attachments]\n", 1)
        assert other.attachment_id in body
        assert other.attachment_id not in block
        assert f"- expired:{expired.attachment_id} (原附件已过期)" in block
        assert "转写第一行\n转写第二行\n转写第三行" in block
        paths = re.findall(r"path=([^\s)]+)", block)
        assert len(paths) == 2
        assert audio.local_path not in paths
        assert keep.local_path not in paths
        for rel in paths:
            assert (stack.attachments.root / rel).is_file()
        # Other thread attachment directory was never cloned into child.
        assert all(
            other.attachment_id not in p.name
            for p in stack.attachments.root.rglob("*")
            if stack.attachments.root / rel in p.parents
        )
    finally:
        await stack.close()


def test_ui_regen_buttons_follow_thread_busy_and_approval_gate() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let focusedAgent = '';\n"
        "const regenCalls = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  activeAgent: () => focusedAgent,\n"
        "  onRegenerate: async (tid, model) => {\n"
        "    regenCalls.push([tid, model]);\n"
        "  },\n"
        "});\n"
        "feed.applyHistory([\n"
        "  { task_id: 't1', session_id: 's1', kind: 'ingress',\n"
        "    specialist: 'main', prompt: 'Q1', status: 'done' },\n"
        "], [\n"
        "  { seq: 1, task_id: 't1', session_id: 's1', specialist: 'main',\n"
        "    kind: 'final', payload: { text: 'A1' } },\n"
        "]);\n"
        "const view = feed.turns.get('t1');\n"
        "const regenBtn = view.root.querySelector('.turn-regen-btn');\n"
        "const modelBtn = view.root.querySelector('.turn-model-btn');\n"
        "const copyBtn = view.root.querySelector('.turn-copy-btn');\n"
        "const snap = () => ({\n"
        "  regenDisabled: regenBtn.disabled,\n"
        "  modelDisabled: modelBtn.disabled,\n"
        "  copyDisabled: Boolean(copyBtn.disabled),\n"
        "  regenTitle: regenBtn.title,\n"
        "  modelTitle: modelBtn.title,\n"
        "});\n"
        "const emit = (kind, task_id, payload, specialist = 'main') => {\n"
        "  const session_id = task_id === 'tc' ? 's2' : 's1';\n"
        "  feed.applyEvent({ kind, task_id, session_id, specialist, payload });\n"
        "};\n"
        "const idle = snap();\n"
        "// Start a new running turn in the same thread.\n"
        "feed.appendUserMessage('Q2', 't2', { specialist: 'main' });\n"
        "const running = snap();\n"
        "regenBtn.onclick({ stopPropagation() {} });\n"
        "modelBtn.onclick({ stopPropagation() {} });\n"
        "// Settle t2 -> buttons recover.\n"
        "emit('final', 't2', { text: 'A2' });\n"
        "const afterSettle = snap();\n"
        "// Enter need_decision on t2.\n"
        "emit('need_decision', 't2', { approval_id: 'ap1', text: 'ok?' });\n"
        "const waiting = snap();\n"
        "// Approve -> resumes running (still gated), then final -> recover.\n"
        "emit('state_sync', 't2', { state: 'decided', decision: 'approve' });\n"
        "const resumed = snap();\n"
        "emit('final', 't2', { text: 'A2b' });\n"
        "const afterDecision = snap();\n"
        "// Cross-specialist busy still gates regen when filtered to main.\n"
        "focusedAgent = 'main';\n"
        "feed.applyFilter();\n"
        "emit('step', 'tc', { step: 1, status: 'running' }, 'coder');\n"
        "const coderRunningFiltered = snap();\n"
        "emit('final', 'tc', { text: 'done' }, 'coder');\n"
        "const afterCoderDone = snap();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  idle, running, afterSettle, waiting, resumed, afterDecision,\n"
        "  coderRunningFiltered, afterCoderDone, regenCalls,\n"
        "}));"
    )
    assert out["idle"]["regenDisabled"] is False
    assert out["idle"]["modelDisabled"] is False
    for phase in ("running", "waiting", "resumed", "coderRunningFiltered"):
        state = out[phase]
        assert state["regenDisabled"] is True, phase
        assert state["modelDisabled"] is True, phase
        assert state["copyDisabled"] is False, phase
        assert state["regenTitle"] != out["idle"]["regenTitle"], phase
        assert state["modelTitle"] != out["idle"]["modelTitle"], phase
    for phase in ("afterSettle", "afterDecision", "afterCoderDone"):
        state = out[phase]
        assert state["regenDisabled"] is False, phase
        assert state["modelDisabled"] is False, phase
        assert state["regenTitle"] == out["idle"]["regenTitle"], phase
        assert state["modelTitle"] == out["idle"]["modelTitle"], phase
    assert out["regenCalls"] == []


async def test_task_detail_returns_full_redacted_prompt_beyond_64kb(
    tmp_path: Path,
) -> None:
    stack = await _make_stack(tmp_path)
    tk = "web:detail_full"
    secret_head = "ghp_" + "a1B2" * 6
    secret_tail = "ghp_" + "z9Y8" * 6
    long_prompt = (
        f"HEAD_MARKER token={secret_head}\n"
        + ("中段长文本" * 20_000)
        + f"\nTAIL_MARKER token={secret_tail} END_SENTINEL"
    )
    assert len(long_prompt.encode("utf-8")) > 200_000
    try:
        t1, _sid = await _seed_manual_turn(
            stack, tk, long_prompt, event_id="ev_detail_full"
        )
        async with _authed_client(stack) as client:
            r = await client.get(f"/api/threads/{tk}/tasks/{t1}")
            assert r.status_code == 200
            body = r.json()
            assert body["ok"] is True
            assert body["prompt_truncated"] is False
            assert "HEAD_MARKER" in body["prompt"]
            assert "TAIL_MARKER" in body["prompt"]
            assert body["prompt"].endswith("END_SENTINEL")
            assert secret_head not in body["prompt"]
            assert secret_tail not in body["prompt"]
            assert body["prompt"].count("[REDACTED]") == 2
            assert len(body["prompt"].encode("utf-8")) > 200_000

            # History list preview remains bounded for performance.
            hist = await client.get(f"/api/threads/{tk}/history?compact=0")
            turn = next(t for t in hist.json()["turns"] if t["task_id"] == t1)
            assert turn["prompt_truncated"] is True
            assert len(turn["prompt"]) < 3000
    finally:
        await stack.close()


async def test_regenerate_attachment_block_matches_web_envelope_byte_for_byte(
    tmp_path: Path,
) -> None:
    stack = await _make_stack(tmp_path)
    tk = "web:regen_att_parity"
    try:
        img = stack.attachments.save_bytes(
            tk, "shot.png", "image/png", b"\x89PNG\r\n\x1a\nparity"
        )
        aud = stack.attachments.save_bytes(
            tk, "voice.opus", "audio/opus", b"OggS-parity"
        )
        aud_updated = stack.attachments.update_transcript(
            aud.attachment_id, "[语音转写] 检查 style.css | 第 2 行"
        )
        assert aud_updated is not None
        aud = aud_updated
        base_text = "带图和语音重跑"
        prompt = f"{base_text}\n\n" + format_attachments_block([img, aud])
        dec = await stack.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_att_parity",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt=prompt,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                attachments=(img, aud),
            )
        )
        assert dec.task is not None
        t1 = dec.task
        await stack.ledger.set_task_status(t1.task_id, TaskStatus.DONE)
        async with _authed_client(stack) as client:
            resp = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={"task_id": t1.task_id, "idempotency_key": "att-parity"},
            )
            assert resp.status_code == 200, resp.text
            child_tk = resp.json()["thread_key"]
            await stack.sched.drain()

        child_tasks = await stack.ledger.list_tasks_for_thread(child_tk)
        assert len(child_tasks) == 1
        replayed = child_tasks[0]
        cloned_refs = tuple(
            ref
            for aid in (img.attachment_id, aud.attachment_id)
            if (ref := stack.attachments.get_ref(aid)) is not None
        )
        expected_env = _web_envelope(
            tk=child_tk,
            text=base_text,
            refs=cloned_refs,
            payload={},
        )
        assert replayed.prompt == expected_env.prompt
        assert "[语音转写] 检查 style.css | 第 2 行" in replayed.prompt
    finally:
        await stack.close()


async def test_regenerate_earlier_turn_rejected_while_later_turn_running(
    tmp_path: Path,
) -> None:
    stack = await _make_stack(tmp_path)
    tk = "web:regen_thread_busy_guard"
    try:
        async with _authed_client(stack) as client:
            r1 = await client.post(
                f"/api/threads/{tk}/messages", json={"text": "第一轮"}
            )
            assert r1.status_code == 200
            await stack.sched.drain()
            r2 = await client.post(
                f"/api/threads/{tk}/messages", json={"text": "第二轮"}
            )
            assert r2.status_code == 200
            await stack.sched.drain()
            top = [
                t
                for t in await stack.ledger.list_tasks_for_thread(tk)
                if t.parent_task_id is None
            ]
            assert len(top) == 2
            busy_dec = await stack.ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_busy_g1",
                    source=IngressSource.WEB,
                    thread_key=tk,
                    prompt="后续待确认",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert busy_dec.task is not None
            assert await stack.ledger.set_task_status(
                busy_dec.task.task_id, TaskStatus.NEED_DECISION
            )
            resp = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={"task_id": top[0].task_id, "idempotency_key": "busy-g1"},
            )
            assert resp.status_code == 409
            assert resp.json()["error"] == "thread_busy"
    finally:
        await stack.close()


async def test_commit_regenerate_rejects_source_events_appended_after_snapshot(
    tmp_path: Path,
) -> None:
    from nika.core.history_boundary import ForkBusyError
    from nika.runtime.fork_ops import commit_fork, prepare_fork

    stack = await _make_stack(tmp_path)
    tk = "web:regen_fence_max_seq"
    try:
        async with _authed_client(stack) as client:
            r1 = await client.post(
                f"/api/threads/{tk}/messages", json={"text": "第一轮"}
            )
            assert r1.status_code == 200
            await stack.sched.drain()
        top = [
            t
            for t in await stack.ledger.list_tasks_for_thread(tk)
            if t.parent_task_id is None
        ]
        plan = prepare_fork(
            stack.db_path,
            tk,
            anchor_task_id=top[0].task_id,
            exclude_anchor=True,
        )
        sid = top[0].session_id
        epoch, last_seq, last_turn = await stack.store.attach_writer(sid)
        await stack.store.append(
            sid,
            epoch,
            last_seq + 1,
            [
                NewEvent(
                    EventType.USER_MESSAGE,
                    last_turn + 1,
                    0,
                    payload={
                        "input_id": "web:late_append",
                        "message": message_to_data(
                            Message(role="user", content="迟到写入")
                        ),
                    },
                )
            ],
        )
        try:
            commit_fork(stack.db_path, plan)
        except ForkBusyError as exc:
            assert str(exc) == "session_changed"
        else:
            raise AssertionError("expected session_changed fence rejection")
    finally:
        await stack.close()


async def test_regenerate_idempotent_replay_allowed_when_source_later_busy(
    tmp_path: Path,
) -> None:
    stack = await _make_stack(tmp_path)
    tk = "web:regen_replay_after_busy"
    try:
        async with _authed_client(stack) as client:
            r1 = await client.post(
                f"/api/threads/{tk}/messages", json={"text": "第一轮"}
            )
            assert r1.status_code == 200
            await stack.sched.drain()
            top = [
                t
                for t in await stack.ledger.list_tasks_for_thread(tk)
                if t.parent_task_id is None
            ]
            first = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={
                    "task_id": top[0].task_id,
                    "idempotency_key": "replay-b1",
                },
            )
            assert first.status_code == 200
            await stack.sched.drain()
            r2 = await client.post(
                f"/api/threads/{tk}/messages", json={"text": "后续轮"}
            )
            assert r2.status_code == 200
            await stack.sched.drain()
            later = [
                t
                for t in await stack.ledger.list_tasks_for_thread(tk)
                if t.parent_task_id is None and t.task_id != top[0].task_id
            ]
            src_tk = str(first.json()["thread_key"])
            busy_src = await stack.ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_src_busy",
                    source=IngressSource.WEB,
                    thread_key=src_tk,
                    prompt="源话题待确认",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert busy_src.task is not None
            assert await stack.ledger.set_task_status(
                busy_src.task.task_id, TaskStatus.NEED_DECISION
            )
            assert later
            replay = await client.post(
                f"/api/threads/{tk}/regenerate",
                json={
                    "task_id": top[0].task_id,
                    "idempotency_key": "replay-b1",
                },
            )
            assert replay.status_code == 200
            assert replay.json()["thread_key"] == first.json()["thread_key"]
    finally:
        await stack.close()


def test_ui_blocked_final_does_not_lock_regenerate_button() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory([\n"
        "  { task_id: 't1', session_id: 's1', kind: 'dispatch', specialist: 'coder', prompt: 'hi', status: 'blocked' },\n"
        "  { task_id: 'u1', session_id: 's0', kind: 'ingress', specialist: 'main', prompt: 'q', status: 'done' },\n"
        "], [\n"
        "  { seq: 1, task_id: 't1', session_id: 's1', specialist: 'coder', kind: 'agent_report', payload: { text: 'blocked', alert_reason: 'blocked', report_status: 'blocked' } },\n"
        "  { seq: 2, task_id: 'u1', session_id: 's0', specialist: 'main', kind: 'final', payload: { text: 'done' } },\n"
        "]);\n"
        "feed.syncRunning();\n"
        "const btn = feed.turns.get('u1').root.querySelector('.turn-regen-btn');\n"
        "process.stdout.write(JSON.stringify({ disabled: Boolean(btn.disabled), title: btn.title || '' }));"
    )
    assert out["disabled"] is False


def test_sync_regen_gate_runs_before_replaying_and_sig_return() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView, { onRegenerate: async () => {} });\n"
        "feed.applyHistory([\n"
        "  { task_id: 't1', session_id: 's1', kind: 'ingress', specialist: 'main', prompt: 'Q1', status: 'done' },\n"
        "], [\n"
        "  { seq: 1, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'final', payload: { text: 'A1' } },\n"
        "]);\n"
        "const btn1 = feed.turns.get('t1').root.querySelector('.turn-regen-btn');\n"
        "// During replay, syncRunning must still gate regen buttons even though\n"
        "// running-hook emission is suppressed while replaying.\n"
        "feed.replaying = true;\n"
        "feed.syncRunning();\n"
        "const duringReplay = btn1.disabled;\n"
        "feed.replaying = false;\n"
        "feed.syncRunning();\n"
        "const afterReplay = btn1.disabled;\n"
        "// Start t2 running so activeSig is primed, then add a new settled turn\n"
        "// without changing activeSig; syncRunning must still sync the new card.\n"
        "feed.appendUserMessage('Q2', 't2', { specialist: 'main' });\n"
        "const tLate = feed.ensureTurn('t_late', 'main', 's1');\n"
        "tLate.isTopLevel = true;\n"
        "feed.settleTurn(tLate, { text: 'earlier', terminal: true });\n"
        "const btnLate = tLate.root.querySelector('.turn-regen-btn');\n"
        "feed.syncRunning();\n"
        "const lateDisabled = btnLate.disabled;\n"
        "const lateTitle = btnLate.title;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  duringReplay, afterReplay, lateDisabled, lateTitle,\n"
        "}));"
    )
    assert out["duringReplay"] is True
    assert out["afterReplay"] is False
    assert out["lateDisabled"] is True
    assert "运行" in out["lateTitle"]
