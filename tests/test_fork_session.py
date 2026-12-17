"""End-to-end invariant tests for two-phase compacted snapshot session fork."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace as SimpleEvent
from typing import Any

import httpx
import pytest
from nextloop import (
    Completed,
    EventType,
    Message,
    NewEvent,
    SurfaceOp,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolResultMode,
    ToolSpec,
    new_id,
)
from nextloop.events.codec import message_to_data
from nextloop.events.outcome import outcome_event
from nextloop.events.pending import pending_inputs
from nextloop.events.project import (
    _require_paired_tool_intents,
    compaction_events,
)
from nextloop.execute.result_read import _read_handler

from nika.cli import run_cli
from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.attachments import AttachmentStore, format_attachments_block
from nika.core.history_boundary import (
    ForkBoundaryError,
    ForkBusyError,
    ForkNotFoundError,
)
from nika.core.tool_provenance import ProvenanceEventStore
from nika.core.tools import NikaToolRuntime
from nika.runtime.events import OutputEventBus
from nika.runtime.fork_ops import commit_fork, fork_thread, prepare_fork
from nika.runtime.history_view import HISTORY_CACHE, compact_history_events
from nika.runtime.sessions import (
    SESSION_CTL_SPEC,
    _refine_session_spec,
    register_session_tools,
)
from nika.skills.trace_tools import purge_eligible_threads
from nika.storage.db import ChildTaskSpec, NikaLedger
from nika.storage.ledger_records import truncate_thread_title
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import build_ledger_store, run_web_module

_PAGED_SPEC = ToolSpec(
    name="bash",
    description="run",
    parameters={"type": "object", "properties": {}},
    result_mode=ToolResultMode.PAGED,
)


@dataclass
class _Env:
    db_path: Path
    ledger: NikaLedger
    store: ProvenanceEventStore
    attachments: AttachmentStore

    async def close(self) -> None:
        await self.store.close()
        await self.ledger.close()


def _same_inode(a: Path, b: Path) -> bool:
    return a.samefile(b)


def _make_env(tmp_path: Path) -> _Env:
    ls = build_ledger_store(tmp_path / "fork.db")
    return _Env(
        db_path=ls.path,
        ledger=ls.ledger,
        store=ls.store,
        attachments=AttachmentStore(tmp_path / "attachments"),
    )


def _msg(
    role: str,
    content: str = "",
    *,
    calls: tuple[ToolCall, ...] = (),
    call_id: str | None = None,
) -> dict[str, Any]:
    return message_to_data(
        Message(
            role=role,
            content=content,
            tool_calls=calls,
            tool_call_id=call_id,
        )
    )


async def _run_session_turn(
    env: _Env,
    sid: str,
    turn: int,
    *,
    input_id: str,
    prompt: str,
    reply: str,
    tool_output: str = "",
    extra_after_assistant: list[NewEvent] | None = None,
    finish_turn: bool = True,
) -> str | None:
    epoch, last_seq, _ = await env.store.attach_writer(sid)
    seq = last_seq + 1
    drafts: list[NewEvent] = [
        NewEvent(
            EventType.INPUT_ACCEPTED,
            turn,
            0,
            payload={"input_id": input_id, "content": prompt},
        ),
        NewEvent(EventType.TURN_START, turn, 0),
        NewEvent(EventType.STEP_START, turn, 1),
        NewEvent(
            EventType.USER_MESSAGE,
            turn,
            1,
            surface_op=SurfaceOp.APPEND,
            payload={"input_id": input_id, "message": _msg("user", prompt)},
        ),
    ]
    paged_eid: str | None = None
    if tool_output:
        call = ToolCall(
            call_id=f"call_{turn}",
            name="bash",
            arguments='{"command":"ls"}',
            operation_id=f"op_{turn}",
        )
        drafts.append(
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                turn,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={"message": _msg("assistant", calls=(call,))},
            )
        )
        drafts.append(
            NewEvent(
                EventType.TOOL_CALL,
                turn,
                1,
                payload={
                    "call_id": call.call_id,
                    "operation_id": call.operation_id,
                    "name": call.name,
                    "arguments": call.arguments,
                },
            )
        )
        drafts.append(
            NewEvent(
                EventType.STEP_END, turn, 1, payload={"status": "next_step"}
            )
        )
        drafts.append(NewEvent(EventType.STEP_START, turn, 2))
        result = outcome_event(
            call,
            Completed(tool_output),
            turn=turn,
            step=2,
            spec=_PAGED_SPEC,
            result_bytes=2048,
        )
        paged_eid = result.event_id
        drafts.append(result)
    if extra_after_assistant:
        drafts.extend(extra_after_assistant)
    step = 3 if tool_output else 2
    if not tool_output:
        drafts.append(
            NewEvent(
                EventType.STEP_END, turn, 1, payload={"status": "next_step"}
            )
        )
        drafts.append(NewEvent(EventType.STEP_START, turn, 2))
    drafts.append(
        NewEvent(
            EventType.ASSISTANT_MESSAGE,
            turn,
            step,
            surface_op=SurfaceOp.APPEND,
            payload={"message": _msg("assistant", reply)},
        )
    )
    drafts.append(
        NewEvent(
            EventType.FINAL_MESSAGE,
            turn,
            step,
            payload={"final_message_id": f"fm_{turn}", "content": reply},
        )
    )
    drafts.append(
        NewEvent(EventType.STEP_END, turn, step, payload={"status": "finalize"})
    )
    if finish_turn:
        status = "interrupted" if extra_after_assistant else "succeeded"
        drafts.append(
            NewEvent(
                EventType.TURN_END,
                turn,
                step,
                payload={"status": status, "final_message_id": f"fm_{turn}"},
            )
        )
    await env.store.append(sid, epoch, seq, drafts)
    return paged_eid


async def _seed_ingress_turn(
    env: _Env,
    tk: str,
    turn: int,
    *,
    prompt: str,
    reply: str = "",
    source: IngressSource = IngressSource.WEB,
    reply_target: ReplyTarget | None = None,
    tool_output: str = "",
    noisy_frames: int = 12,
    settle: bool = True,
) -> tuple[str, str, str | None]:
    body = reply or f"reply-{turn}"
    envelope = IngressEnvelope(
        event_id=f"ev_in_{tk}_{turn}_{new_id('x')[-6:]}",
        source=source,
        thread_key=tk,
        prompt=prompt,
        reply_target=reply_target or ReplyTarget(ReplyKind.WEB_ONLY),
    )
    dec = await env.ledger.accept_ingress(envelope)
    assert dec.task is not None
    dec_task = dec.task
    tid = dec_task.task_id
    sid = dec_task.session_id
    await env.ledger.mark_task_running(tid)
    paged_eid = await _run_session_turn(
        env,
        sid,
        turn,
        input_id=envelope.event_id,
        prompt=prompt,
        reply=body,
        tool_output=tool_output,
    )
    frames: list[tuple[str, dict[str, Any]]] = [
        ("task_started", {"prompt": prompt, "kind": "ingress"}),
    ]
    for s in range(1, 4):
        frames.append(("step", {"step": s, "status": "running"}))
        frames.append(
            (
                "step",
                {
                    "step": s,
                    "channel": "tool_call",
                    "index": 0,
                    "tools": [
                        {"name": "bash", "args_summary": "ls", "done": False}
                    ],
                },
            )
        )
        frames.append(
            (
                "step",
                {
                    "step": s,
                    "channel": "tool_call",
                    "index": 0,
                    "tools": [
                        {"name": "bash", "args_summary": "`ls`", "done": True}
                    ],
                },
            )
        )
        frames.append(("step", {"step": s, "status": "done", "label": "done"}))
    for _ in range(noisy_frames):
        frames.append(("text_delta", {"step": 2, "delta": body + " "}))
    frames.append(("final", {"text": body, "telemetry": "10 tok"}))
    await env.ledger.append_output_events_batch(
        thread_key=tk,
        task_id=tid,
        session_id=sid,
        specialist="main",
        items=frames,  # type: ignore[arg-type]
    )
    if settle:
        await env.ledger.settle_delivered(tid, f"fm_{turn}", body)
    return tid, sid, paged_eid


_FAKE_SK = "sk-" + "abcdefghijklmnopqrstuvwx"


@pytest.mark.parametrize(
    ("prompt", "leaks"),
    (
        (_FAKE_SK + " 帮我排查网关报错", (_FAKE_SK[:15],)),
        ("Cookie: session=abcdef1234567890 打不开", ("abcdef1234567890", "session=abc")),
        ("password=hunter2hunter2 登录失败", ("hunter2hunter2",)),
    ),
)
async def test_fork_default_title_is_redacted_and_matches_list_title(
    tmp_path: Path, prompt: str, leaks: tuple[str, ...]
) -> None:
    env = _make_env(tmp_path)
    tk = "web:secret_parent"
    try:
        await _seed_ingress_turn(env, tk, 1, prompt=prompt)
        list_auto = (await env.ledger.first_prompts_for_threads([tk]))[tk]
        tip = await fork_thread(
            env.ledger, env.store, env.attachments, thread_key=tk
        )
        assert len(tip.custom_title) <= 20
        assert tip.custom_title.endswith("…") or tip.custom_title.endswith("(分支)")
        # The default child name is derived from the same redacted auto title
        # the sidebar list shows, never from the raw prompt.
        assert tip.custom_title == truncate_thread_title(
            (list_auto or tk) + " (分支)"
        ), (tip.custom_title, list_auto)
        for leak in leaks:
            assert leak not in tip.custom_title, (leak, tip.custom_title)
            assert leak not in list_auto, (leak, list_auto)
    finally:
        await env.close()


async def test_tip_and_historical_anchor_fork_exclude_future(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "web:parent"
    try:
        t1, sid, _ = await _seed_ingress_turn(env, tk, 1, prompt="第一轮问题")
        t2, _, _ = await _seed_ingress_turn(env, tk, 2, prompt="第二轮问题")
        t3, _, _ = await _seed_ingress_turn(env, tk, 3, prompt="第三轮秘密")
        await env.ledger.set_thread_title(tk, "原始会话")

        tip = await fork_thread(
            env.ledger, env.store, env.attachments, thread_key=tk
        )
        assert tip.thread_key.startswith("web:")
        assert tip.thread_key != tk
        assert tip.title.endswith("(分支)") or tip.title.endswith("…")
        assert len(tip.custom_title) <= 20

        child_thread = await env.ledger.get_thread(tip.thread_key)
        assert child_thread is not None
        assert child_thread.source == "web"
        assert child_thread.active_task_id is None
        assert child_thread.forked_from_thread_key == tk
        assert child_thread.forked_from_task_id == t3
        assert child_thread.dreamed_at is not None

        hist = await fork_thread(
            env.ledger,
            env.store,
            env.attachments,
            thread_key=tk,
            anchor_task_id=t1,
        )
        child_tasks = await env.ledger.list_tasks_for_thread(hist.thread_key)
        assert [t.prompt for t in child_tasks] == ["第一轮问题"]
        assert child_tasks[0].task_id != t1
        assert child_tasks[0].session_id != sid
        parent_task = await env.ledger.get_task(t1)
        assert parent_task is not None
        assert child_tasks[0].created_at == parent_task.created_at

        child_sid = child_tasks[0].session_id
        surface = await env.store.load_surface(child_sid)
        parent_surface = await env.store.load_surface(sid)
        assert [e.turn for e in surface] == [
            e.turn for e in parent_surface if e.turn <= 1
        ]
        texts = [e.payload for e in surface]
        assert not any("第三轮秘密" in json.dumps(p) for p in texts)
        assert not any("第二轮问题" in json.dumps(p) for p in texts)

        # Child writer attaches at epoch=1 and continues seq/turn seamlessly.
        epoch, last_seq, last_turn = await env.store.attach_writer(child_sid)
        assert (epoch, last_turn) == (1, 1)
        await _run_session_turn(
            env,
            child_sid,
            last_turn + 1,
            input_id="ev_child_next",
            prompt="分支继续",
            reply="分支回答",
        )
        continued = await env.store.load_surface(child_sid)
        assert continued[-1].turn == 2
        assert [
            e.seq for e in await env.store.load_recovery(child_sid)
        ] == list(range(1, last_seq + 11))

        # Cursor invariant I-10: last_output_seq matches local AUTOINCREMENT.
        evs = await env.ledger.list_output_events(hist.thread_key, limit=500)
        child_hist_thread = await env.ledger.get_thread(hist.thread_key)
        assert child_hist_thread is not None
        assert child_hist_thread.last_output_seq == evs[-1].seq
        assert all(e.task_id == child_tasks[0].task_id for e in evs)
        assert len(evs) < 15  # noisy step/delta frames compacted away
        assert t2 != t1
    finally:
        await env.close()


async def test_active_thread_tip_409_but_prior_settled_anchor_succeeds(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "web:active"
    try:
        t1, sid, _ = await _seed_ingress_turn(env, tk, 1, prompt="已完成轮次")
        t2, _, _ = await _seed_ingress_turn(
            env, tk, 2, prompt="正在运行轮次", settle=False
        )
        await env.ledger.append_output_event(
            thread_key=tk,
            task_id=t2,
            session_id=sid,
            specialist="main",
            kind="text_delta",
            payload={"step": 1, "delta": "半截流式输出"},
        )
        with pytest.raises(ForkBusyError):
            await fork_thread(env.ledger, env.store, None, thread_key=tk)
        with pytest.raises(ForkBusyError):
            await fork_thread(
                env.ledger, env.store, None, thread_key=tk, anchor_task_id=t2
            )
        res = await fork_thread(
            env.ledger, env.store, None, thread_key=tk, anchor_task_id=t1
        )
        tasks = await env.ledger.list_tasks_for_thread(res.thread_key)
        assert [t.prompt for t in tasks] == ["已完成轮次"]
        evs = await env.ledger.list_output_events(res.thread_key, limit=100)
        assert not any("半截流式" in json.dumps(dict(e.payload)) for e in evs)
    finally:
        await env.close()


async def test_interrupted_dangling_turn_steps_back_to_clean_boundary(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "web:crash"
    try:
        t1, sid, _ = await _seed_ingress_turn(env, tk, 1, prompt="正常首轮")
        # Turn 2 crashes mid-tool-call AND leaves an unconsumed steer input.
        dec = await env.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_crash_t2",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt="第二轮跑到一半崩了",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        t2 = dec.task.task_id
        await env.ledger.mark_task_running(t2)
        dangling_call = ToolCall(
            call_id="call_dangling",
            name="bash",
            arguments="{}",
            operation_id="op_dangling",
        )
        await _run_session_turn(
            env,
            sid,
            2,
            input_id="ev_crash_t2",
            prompt="第二轮跑到一半崩了",
            reply="",
            extra_after_assistant=[
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    2,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "message": _msg("assistant", calls=(dangling_call,))
                    },
                ),
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    2,
                    1,
                    payload={
                        "input_id": "steer_ghost",
                        "content": "未消费steer",
                    },
                ),
            ],
            finish_turn=True,
        )
        await env.ledger.set_task_status(t2, TaskStatus.INTERRUPTED)

        res = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        child_sid = res.session_map[sid]
        surface = await env.store.load_surface(child_sid)
        _require_paired_tool_intents(surface)
        recovery = await env.store.load_recovery(child_sid)
        assert pending_inputs(recovery) == ()
        assert max(e.turn for e in recovery) == 1
        assert not any(
            e.payload.get("input_id") == "steer_ghost" for e in recovery
        )
        epoch, last_seq, _ = await env.store.attach_writer(child_sid)
        appended = await env.store.append(
            child_sid,
            epoch,
            last_seq + 1,
            [NewEvent(EventType.TURN_START, 2, 0)],
        )
        assert appended[0].seq == last_seq + 1
        assert t1 != t2
    finally:
        await env.close()


async def test_first_turn_dangling_raises_422_and_other_specialist_starts_empty(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "web:bad_first"
    try:
        dec = await env.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_only_crash",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt="首轮即崩",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        sid = dec.task.session_id
        await env.ledger.mark_task_running(tid)
        call = ToolCall(
            call_id="c1", name="bash", arguments="{}", operation_id="o1"
        )
        await _run_session_turn(
            env,
            sid,
            1,
            input_id="ev_only_crash",
            prompt="首轮即崩",
            reply="",
            extra_after_assistant=[
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={"message": _msg("assistant", calls=(call,))},
                )
            ],
        )
        await env.ledger.set_task_status(tid, TaskStatus.INTERRUPTED)
        with pytest.raises(ForkBoundaryError):
            await fork_thread(env.ledger, env.store, None, thread_key=tk)

        # Add a clean main turn 2? Instead verify a consult child with a
        # dangling tool call starts empty while a clean parent turn forks.
        tk2 = "web:clean_main_dirty_consult"
        t_main, main_sid, _ = await _seed_ingress_turn(
            env, tk2, 1, prompt="主会话正常", settle=False
        )
        consult = await env.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=t_main,
                origin_event_id=t_main,
                origin_call_id="op_consult_1",
                thread_key=tk2,
                kind=TaskKind.CONSULT,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="帮我盲审",
            )
        )
        await env.ledger.mark_task_running(consult.task_id)
        await _run_session_turn(
            env,
            consult.session_id,
            1,
            input_id=consult.task_id,
            prompt="帮我盲审",
            reply="",
            extra_after_assistant=[
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={"message": _msg("assistant", calls=(call,))},
                )
            ],
        )
        await env.ledger.append_output_event(
            thread_key=tk2,
            task_id=consult.task_id,
            session_id=consult.session_id,
            specialist="coder",
            kind="error",
            payload={"text": "interrupted"},
        )
        await env.ledger.set_task_status(
            consult.task_id, TaskStatus.INTERRUPTED
        )
        await env.ledger.append_output_event(
            thread_key=tk2,
            task_id=t_main,
            session_id=main_sid,
            specialist="main",
            kind="final",
            payload={"text": "reply-1"},
        )
        await env.ledger.settle_delivered(t_main, "fm_1", "reply-1")
        res = await fork_thread(env.ledger, env.store, None, thread_key=tk2)
        child_main = await env.store.load_recovery(res.session_map[main_sid])
        child_consult = await env.store.load_recovery(
            res.session_map[consult.session_id]
        )
        assert len(child_main) > 0
        assert child_consult == ()
    finally:
        await env.close()


async def test_pagination_event_id_remapped_and_readable(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "web:paged"
    try:
        big_output = "".join(
            f"line {i:04d}: payload-data-block\n" for i in range(300)
        )
        _, sid, old_eid = await _seed_ingress_turn(
            env, tk, 1, prompt="读大日志", tool_output=big_output
        )
        assert old_eid is not None
        res = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        child_sid = res.session_map[sid]
        surface = await env.store.load_surface(child_sid)
        tool_results = [
            e for e in surface if e.event_type == EventType.TOOL_RESULT
        ]
        assert len(tool_results) == 1
        new_eid = tool_results[0].event_id
        assert new_eid != old_eid
        header = tool_results[0].payload["message"]["content"]
        m = re.search(r"\[Tool result page: event_id=([A-Za-z0-9_]+)", header)
        assert m is not None
        assert m.group(1) == new_eid

        fetched = await env.store.get_event(child_sid, new_eid)
        assert fetched is not None
        assert await env.store.get_event(child_sid, old_eid) is None
        reader = _read_handler(env.store)
        ctx = ToolContext(
            session_id=child_sid, turn=1, step=1, cancel=asyncio.Event()
        )
        page = await reader(
            {"event_id": new_eid, "offset": 4096, "limit": 2048}, ctx
        )
        assert not page.is_error
        assert f"event_id={new_eid} offset=4096" in page.content
        assert "line 0" in page.content
    finally:
        await env.close()


async def test_compaction_epoch_and_working_context_preserved(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "web:compact"
    try:
        _, sid, _ = await _seed_ingress_turn(env, tk, 1, prompt="旧历史一")
        await _seed_ingress_turn(env, tk, 2, prompt="旧历史二")
        surface = await env.store.load_surface(sid)
        epoch, last_seq, _ = await env.store.attach_writer(sid)
        comp = compaction_events(
            "前两轮摘要：讨论了旧历史一和二。",
            surface,
            turn=3,
            step=0,
        )
        await env.store.append(sid, epoch, last_seq + 1, comp)
        await _seed_ingress_turn(env, tk, 3, prompt="压缩后的第三轮")

        res = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        child_sid = res.session_map[sid]
        child_surface = await env.store.load_surface(child_sid)
        parent_surface = await env.store.load_surface(sid)
        assert len(child_surface) == len(parent_surface)
        for pe, ce in zip(parent_surface, child_surface, strict=True):
            assert (pe.seq, pe.turn, pe.step, pe.event_type, pe.surface_op) == (
                ce.seq,
                ce.turn,
                ce.step,
                ce.event_type,
                ce.surface_op,
            )
            assert pe.payload == ce.payload
        epochs = [e for e in child_surface if e.surface_op == SurfaceOp.EPOCH]
        assert len(epochs) == 1
        assert epochs[0].payload["source_seqs"] is not None
    finally:
        await env.close()


async def test_partial_compaction_fork_preserves_tail_and_remaps_fold_stubs(
    tmp_path: Path,
) -> None:
    from nextloop import LoopConfig
    from nextloop.events.project import project_events, select_compaction_cut

    env = _make_env(tmp_path)
    tk = "web:partial-compact"
    try:
        sid = ""
        for turn in range(1, 5):
            body = f"turn-{turn}-" + "log-line-payload\n" * 800
            _, sid, _ = await _seed_ingress_turn(
                env, tk, turn, prompt=f"第 {turn} 轮", tool_output=body
            )
        surface = list(await env.store.load_surface(sid))
        cut = select_compaction_cut(
            surface, current_turn=5, keep_recent_turns=2, keep_recent_steps=8
        )
        assert cut is not None
        retained_from = next(e.seq for e in surface if e.seq > cut)
        epoch, last_seq, _ = await env.store.attach_writer(sid)
        comp = compaction_events(
            "前两轮摘要",
            surface,
            turn=5,
            step=0,
            retained_from_seq=retained_from,
            ledger="- 保持约束",
            fold_before_seq=last_seq + 1,
        )
        await env.store.append(sid, epoch, last_seq + 1, comp)
        await _seed_ingress_turn(env, tk, 5, prompt="第五轮")

        res = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        child_sid = res.session_map[sid]
        child_surface = await env.store.load_surface(child_sid)
        parent_surface = await env.store.load_surface(sid)
        assert [e.event_type for e in child_surface] == [
            e.event_type for e in parent_surface
        ]
        assert child_surface[0].payload["retained_from_seq"] == retained_from
        assert child_surface[0].payload["ledger"] == "- 保持约束"

        cfg = LoopConfig(
            system_prompt="sys",
            tool_result_fold_bytes=1500,
            compaction_keep_recent_turns=2,
        )
        projected = project_events(
            child_surface,
            session_id=child_sid,
            turn=6,
            step=1,
            config=cfg,
            tools=(),
        ).request.messages
        stubs = [
            m.content
            for m in projected
            if m.content.startswith("[Folded tool result:")
        ]
        assert len(stubs) == 2
        child_results = {
            e.turn: e.event_id
            for e in child_surface
            if e.event_type == EventType.TOOL_RESULT
        }
        reader = _read_handler(env.store)
        ctx = ToolContext(
            session_id=child_sid, turn=6, step=1, cancel=asyncio.Event()
        )
        for turn, stub in zip((3, 4), stubs, strict=True):
            new_eid = child_results[turn]
            assert f"event_id={new_eid} " in stub
            assert f'read_tool_result(event_id="{new_eid}"' in stub
            page = await reader(
                {"event_id": new_eid, "offset": 0, "limit": 2048}, ctx
            )
            assert not page.is_error
            assert f"turn-{turn}-log-line-payload" in page.content
    finally:
        await env.close()


async def test_feishu_dm_fork_isolates_routing_cards_and_side_effects(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "feishu:dm:oc_fork_test"
    target = ReplyTarget(ReplyKind.FEISHU_CARD, channel_id="oc_fork_test")
    try:
        tid, _, _ = await _seed_ingress_turn(
            env,
            tk,
            1,
            prompt="飞书私聊消息",
            source=IngressSource.FEISHU,
            reply_target=target,
        )
        await env.ledger.set_live_card_id(tid, "card_live_1")
        await env.ledger.record_report(
            tid,
            status=ReportStatus.DONE,
            summary="done",
            handoff_target="coder",
        )
        conn = sqlite3.connect(env.db_path)
        schedules_before = conn.execute(
            "SELECT COUNT(*) FROM schedules"
        ).fetchone()[0]
        ingress_before = conn.execute(
            "SELECT COUNT(*) FROM ingress_events"
        ).fetchone()[0]
        conn.close()

        res = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        assert res.thread_key.startswith("web:")
        assert await env.ledger.resolve_dm_thread_key("oc_fork_test") == tk
        child_thread = await env.ledger.get_thread(res.thread_key)
        assert child_thread is not None
        assert child_thread.source == "web"
        for t in await env.ledger.list_tasks_for_thread(res.thread_key):
            assert t.reply_target is None
            assert t.live_card_id is None
            assert t.final_message_id is None
            assert t.pending_approval_scope == ""
            assert t.handoff_target == ""
            assert t.origin_event_id is None
        conn = sqlite3.connect(env.db_path)
        assert (
            conn.execute("SELECT COUNT(*) FROM schedules").fetchone()[0]
            == schedules_before
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM ingress_events").fetchone()[0]
            == ingress_before
        )
        conn.close()
    finally:
        await env.close()


async def test_concurrent_idempotent_and_distinct_forks(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    tk = "web:concurrent"
    try:
        for turn in range(1, 6):
            await _seed_ingress_turn(env, tk, turn, prompt=f"并发第{turn}轮")
        before = len(await env.ledger.list_threads())

        same_key = await asyncio.gather(
            *(
                fork_thread(
                    env.ledger,
                    env.store,
                    None,
                    thread_key=tk,
                    idempotency_key="req-same",
                )
                for _ in range(8)
            )
        )
        assert len({r.thread_key for r in same_key}) == 1
        assert sum(1 for r in same_key if not r.reused) == 1
        mid = await env.ledger.list_threads()
        assert len(mid) == before + 1

        distinct = await asyncio.gather(
            *(
                fork_thread(
                    env.ledger,
                    env.store,
                    None,
                    thread_key=tk,
                    idempotency_key=f"req-distinct-{i}",
                )
                for i in range(8)
            )
        )
        assert len({r.thread_key for r in distinct}) == 8
        assert len(await env.ledger.list_threads()) == before + 9
    finally:
        await env.close()


async def test_commit_fence_detects_concurrent_mutation(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    tk = "web:fence"
    try:
        tid, sid, _ = await _seed_ingress_turn(env, tk, 1, prompt="围栏轮次")
        plan = await asyncio.to_thread(prepare_fork, env.db_path, tk)
        await env.ledger.set_live_card_id(tid, "card_changed")
        with pytest.raises(ForkBusyError):
            await asyncio.to_thread(commit_fork, env.db_path, plan)
        assert len(await env.ledger.list_threads()) == 1

        plan2 = await asyncio.to_thread(prepare_fork, env.db_path, tk)
        await _run_session_turn(
            env, sid, 2, input_id="ev_new", prompt="新轮次", reply="新回复"
        )
        # Prefix cutoff row itself unchanged, but purging the session trips fence.
        await env.store.delete_session(sid)
        with pytest.raises(ForkBusyError):
            await asyncio.to_thread(commit_fork, env.db_path, plan2)
        with pytest.raises(ForkNotFoundError):
            await fork_thread(
                env.ledger, env.store, None, thread_key="web:missing"
            )
    finally:
        await env.close()


async def test_child_replay_dom_equals_parent_prefix_cold_and_hot_cache(
    tmp_path: Path,
) -> None:
    env, tk, parent_tasks = await _run_real_dispatch_thread(tmp_path, turns=2)
    HISTORY_CACHE.clear()
    try:
        ingress = [t for t in parent_tasks if t.kind == TaskKind.INGRESS]
        anchor_tid = ingress[0].task_id
        anchor_updated = ingress[0].updated_at
        # Parent prefix at ingress turn 1 + its settled descendants.
        kept_parent = [
            t
            for t in parent_tasks
            if t.updated_at <= anchor_updated
            and (
                (
                    t.kind == TaskKind.INGRESS
                    and t.created_at <= ingress[0].created_at
                )
                or t.kind != TaskKind.INGRESS
            )
        ]
        kept_ids = [t.task_id for t in kept_parent]
        raw_parent = list(await env.ledger.list_output_events(tk, limit=10000))
        max_seq = max(e.seq for e in raw_parent if e.task_id in kept_ids)
        compacted_parent = compact_history_events(
            [
                e
                for e in raw_parent
                if e.seq <= max_seq and e.task_id in kept_ids
            ],
            kept_task_ids=frozenset(kept_ids),
        )
        from nika.web.http_client_api import _turn_wire_dict
        from nika.web.http_sse import _event_wire_dict

        def _write_payload(
            path: Path, tasks: Sequence[Any], evs: list[dict[str, Any]]
        ) -> None:
            path.write_text(
                json.dumps(
                    {
                        "turns": [_turn_wire_dict(t) for t in tasks],
                        "events": evs,
                    }
                ),
                encoding="utf-8",
            )

        parent_payload = tmp_path / "parent_prefix.json"
        _write_payload(
            parent_payload,
            kept_parent,
            [_event_wire_dict(e) for e in compacted_parent],
        )
        script = f"""
        import {{ readFileSync }} from 'node:fs';
        import {{ FeedView }} from '{_STATIC}turns.js';
        function render(path) {{
          const d = JSON.parse(readFileSync(path, 'utf8'));
          const feed = makeFeedView(FeedView);
          feed.applyHistory(d.turns, d.events);
          for (const v of feed.turns.values()) {{
            v.steps.list.classList.remove('hidden');
            v.steps.render();
          }}
          const snap = (el) => ({{
            tag: el.tagName,
            cls: el.className,
            html: el._innerHTML || '',
            text: el._text || '',
            kids: el.children.map(snap),
          }});
          return JSON.stringify(snap(feed.inner));
        }}
        const a = render('{parent_payload}');
        const b = render('{tmp_path / "child_cold.json"}');
        const c = render('{tmp_path / "child_hot.json"}');
        process.stdout.write(JSON.stringify({{
          coldEq: a === b, hotEq: a === c, len: a.length,
        }}));
        """
        from nika.runtime.history_view import load_windowed_events

        for label, warm in (("cold", False), ("hot", True)):
            if warm:
                await load_windowed_events(env.ledger, tk, parent_tasks)
                hits_before = HISTORY_CACHE.hits
            res = await fork_thread(
                env.ledger,
                env.store,
                None,
                thread_key=tk,
                anchor_task_id=anchor_tid,
            )
            if warm:
                assert HISTORY_CACHE.hits > hits_before
            child_tasks = await env.ledger.list_tasks_for_thread(res.thread_key)
            child_evs = await env.ledger.list_output_events(
                res.thread_key, limit=5000
            )
            _write_payload(
                tmp_path / f"child_{label}.json",
                child_tasks,
                [_event_wire_dict(e) for e in child_evs],
            )
        out = run_web_module(script)
        assert out["len"] > 1000, out
        assert out["coldEq"] is True, out
        assert out["hotEq"] is True, out
    finally:
        HISTORY_CACHE.clear()
        await env.close()


async def test_attachments_hardlinked_and_survive_parent_purge(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "web:with_att"
    try:
        ref = env.attachments.save_bytes(
            tk, "design.txt", "text/plain", b"fork-attachment-bytes"
        )
        prompt = "看下这个附件\n\n" + format_attachments_block([ref])
        _, sid, _ = await _seed_ingress_turn(env, tk, 1, prompt=prompt)
        res = await fork_thread(
            env.ledger, env.store, env.attachments, thread_key=tk
        )
        child_sid = res.session_map[sid]
        child_tasks = await env.ledger.list_tasks_for_thread(res.thread_key)
        assert ref.local_path not in child_tasks[0].prompt
        m = re.search(r"path=([^\s)]+)", child_tasks[0].prompt)
        assert m is not None
        child_rel = m.group(1)
        child_file = env.attachments.root / child_rel
        parent_file = env.attachments.root / ref.local_path
        assert child_file.is_file()
        assert _same_inode(parent_file, child_file)
        surface = await env.store.load_surface(child_sid)
        user_msgs = [
            e for e in surface if e.event_type == EventType.USER_MESSAGE
        ]
        assert child_rel in user_msgs[0].payload["message"]["content"]

        # Physically purge the parent thread; child attachment must survive.
        await env.ledger.archive_thread(tk)
        await env.ledger.mark_thread_dreamed(tk)
        await env.ledger.mark_thread_exported(tk)
        purged = await purge_eligible_threads(
            env.ledger, env.store, env.attachments
        )
        assert tk in purged
        assert not parent_file.exists()
        surviving = env.attachments.get_ref(ref.attachment_id)
        assert surviving is not None
        assert surviving.local_path == child_rel
        assert (
            env.attachments.resolve_path(surviving).read_bytes()
            == b"fork-attachment-bytes"
        )
        assert child_sid in res.session_map.values()
    finally:
        await env.close()


async def test_http_fork_route_auth_statuses_and_wire_fields(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    bus = OutputEventBus(env.ledger)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            event_bus=bus,
            auth=auth,
            ledger=env.ledger,
            attachments=env.attachments,
        )
    )
    tk = "web:http_parent"
    try:
        await _seed_ingress_turn(env, tk, 1, prompt="HTTP分叉测试")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            url = f"/api/threads/{tk}/fork"
            assert (await client.post(url, json={})).status_code == 401
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            assert (
                await client.post("/api/threads/web:nope/fork", json={})
            ).status_code == 404
            ok = await client.post(url, json={"idempotency_key": "http-req-1"})
            assert ok.status_code == 200
            body = ok.json()
            assert body["ok"] is True
            assert body["forked_from_thread_key"] == tk
            again = await client.post(
                url, json={"idempotency_key": "http-req-1"}
            )
            assert again.json()["thread_key"] == body["thread_key"]

            threads = (await client.get("/api/threads")).json()["threads"]
            child_wire = next(
                t for t in threads if t["thread_key"] == body["thread_key"]
            )
            assert child_wire["forked_from_thread_key"] == tk

            # 409 while running
            await _seed_ingress_turn(env, tk, 2, prompt="跑着呢", settle=False)
            assert (await client.post(url, json={})).status_code == 409

            # 422 when only turn has a dangling tool call
            bad_tk = "web:http_dirty"
            dec = await env.ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_http_dirty",
                    source=IngressSource.WEB,
                    thread_key=bad_tk,
                    prompt="脏轮次",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            await env.ledger.mark_task_running(dec.task.task_id)
            call = ToolCall(
                call_id="c9", name="bash", arguments="{}", operation_id="o9"
            )
            await _run_session_turn(
                env,
                dec.task.session_id,
                1,
                input_id="ev_http_dirty",
                prompt="脏轮次",
                reply="",
                extra_after_assistant=[
                    NewEvent(
                        EventType.ASSISTANT_MESSAGE,
                        1,
                        1,
                        surface_op=SurfaceOp.APPEND,
                        payload={"message": _msg("assistant", calls=(call,))},
                    )
                ],
            )
            await env.ledger.set_task_status(
                dec.task.task_id, TaskStatus.INTERRUPTED
            )
            assert (
                await client.post(f"/api/threads/{bad_tk}/fork", json={})
            ).status_code == 422
            assert (
                await client.post(
                    url, json={"title": "x" * 25, "anchor_task_id": "none"}
                )
            ).status_code in (400, 404)
    finally:
        await env.close()


def test_cli_fork_smoke(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    async def _seed() -> str:
        env = _make_env(tmp_path)
        try:
            await _seed_ingress_turn(env, "web:cli_src", 1, prompt="CLI分叉源")
        finally:
            await env.close()
        return "web:cli_src"

    tk = asyncio.run(_seed())
    rc = run_cli(
        [
            "fork",
            tk,
            "--db",
            str(tmp_path / "fork.db"),
            "--home",
            str(tmp_path),
            "--title",
            "CLI分支",
        ],
        env_override={},
    )
    assert rc == 0
    printed = capsys.readouterr().out.strip()
    assert printed.startswith("web:")
    assert printed != tk


async def test_session_ctl_fork_mid_turn_uses_latest_settled_anchor(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    runtime = NikaToolRuntime()
    register_session_tools(runtime, env.store, env.ledger)
    tk = "web:ctl_src"
    try:
        t1, sid, _ = await _seed_ingress_turn(env, tk, 1, prompt="分身分叉首轮")
        await _seed_ingress_turn(
            env, tk, 2, prompt="正在跑第二轮", settle=False
        )
        spec = _refine_session_spec(SESSION_CTL_SPEC, {"action": "fork"})
        assert spec.mode == ToolExecutionMode.EXCLUSIVE
        assert spec.effect == ToolEffect.NON_IDEMPOTENT

        call = ToolCall(
            call_id="call_fork_1",
            name="session_ctl",
            arguments="{}",
            operation_id="op_fork_ctl",
        )

        async def _invoke() -> Completed:
            out = await runtime.execute(
                call,
                {"action": "fork", "title": "探索分支"},
                session_id=sid,
                turn=2,
                step=1,
                cancel=asyncio.Event(),
            )
            assert isinstance(out, Completed)
            return out

        first = await _invoke()
        assert "已分叉会话「探索分支」" in first.content
        m = re.search(r"thread_key=(\S+)", first.content)
        assert m is not None
        child_tk = m.group(1)
        child_thread = await env.ledger.get_thread(child_tk)
        assert child_thread is not None
        assert child_thread.forked_from_task_id == t1
        child_tasks = await env.ledger.list_tasks_for_thread(child_tk)
        assert [t.prompt for t in child_tasks] == ["分身分叉首轮"]

        replay = await _invoke()
        assert child_tk in replay.content
        assert f"session_id={child_tasks[0].session_id}" in replay.content
    finally:
        await env.close()


def test_v8_schema_migrates_fork_columns_and_unique_index(
    tmp_path: Path,
) -> None:
    from nika.storage.ledger_records import SCHEMA_VERSION

    assert SCHEMA_VERSION == 22
    db_path = tmp_path / "legacy_v8.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA user_version = 8;
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            parent_task_id TEXT,
            origin_event_id TEXT,
            origin_call_id TEXT,
            thread_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            specialist TEXT NOT NULL,
            depth INTEGER NOT NULL,
            status TEXT NOT NULL,
            report_status TEXT,
            prompt TEXT NOT NULL,
            reply_target_json TEXT,
            summary TEXT,
            final_message_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            pending_approval_scope TEXT NOT NULL DEFAULT '',
            live_card_id TEXT,
            handoff_target TEXT NOT NULL DEFAULT '',
            async_wait INTEGER NOT NULL DEFAULT 0,
            reply_delivered_at TEXT
        );
        CREATE TABLE threads (
            thread_key TEXT PRIMARY KEY,
            source TEXT NOT NULL DEFAULT 'web',
            workspace TEXT,
            active_task_id TEXT UNIQUE,
            last_session_id TEXT,
            last_specialist TEXT,
            last_task_id TEXT,
            archived_at TEXT,
            dreamed_at TEXT,
            exported_at TEXT,
            purged_at TEXT,
            last_output_seq INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            focus_specialist TEXT NOT NULL DEFAULT 'main',
            custom_title TEXT NOT NULL DEFAULT '',
            group_id TEXT,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO threads(thread_key, updated_at) VALUES ('web:old', '2026-01-01');
        """
    )
    conn.close()
    ledger = NikaLedger(db_path)
    try:
        cols = {
            str(r["name"])
            for r in ledger._conn.execute("PRAGMA table_info(threads)")
        }
        assert {
            "forked_from_thread_key",
            "forked_from_task_id",
            "fork_request_id",
        } <= cols
        task_cols = {
            str(r["name"])
            for r in ledger._conn.execute("PRAGMA table_info(tasks)")
        }
        assert {"async_wait", "reply_delivered_at"} <= task_cols
        assert (
            ledger._conn.execute("PRAGMA user_version").fetchone()[0]
            == SCHEMA_VERSION
        )
        ledger._conn.execute(
            "INSERT INTO threads(thread_key, updated_at, fork_request_id) "
            "VALUES ('web:f1', '2026-01-01', 'req-1')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            ledger._conn.execute(
                "INSERT INTO threads(thread_key, updated_at, fork_request_id) "
                "VALUES ('web:f2', '2026-01-01', 'req-1')"
            )
    finally:
        asyncio.run(ledger.close())


async def test_session_ctl_fork_by_target_title_and_validation(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    runtime = NikaToolRuntime()
    register_session_tools(runtime, env.store, env.ledger)
    try:
        await _seed_ingress_turn(env, "web:named_src", 1, prompt="按名分叉源")
        await env.ledger.set_thread_title("web:named_src", "目标会话")
        out = await runtime.execute(
            ToolCall(call_id="c_t", name="session_ctl", arguments="{}"),
            {"action": "fork", "target_title": "目标会话"},
            session_id="sess_other",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed)
        assert not out.is_error
        assert "目标会话 (分支)" in out.content

        bad = await runtime.execute(
            ToolCall(call_id="c_bad", name="session_ctl", arguments="{}"),
            {"action": "fork", "target_title": "目标会话", "title": "超" * 21},
            session_id="sess_other",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(bad, Completed)
        assert bad.is_error
    finally:
        await env.close()


def test_attachment_index_rehomes_after_indexed_hardlink_removed(
    tmp_path: Path,
) -> None:
    store = AttachmentStore(tmp_path / "atts")
    ref = store.save_bytes("sess_a", "a.txt", "text/plain", b"hardlink-data")
    cloned = store.clone_refs_for_session([ref], "sess_b")
    new_rel = cloned[ref.local_path]
    assert _same_inode(store.root / ref.local_path, store.root / new_rel)

    # Simulate get_ref noticing the primary path vanished (e.g. external rm).
    (store.root / ref.local_path).unlink()
    (store.root / f"{ref.local_path}.meta.json").unlink()
    got = store.get_ref(ref.attachment_id)
    assert got is not None
    assert got.local_path == new_rel
    assert store.resolve_path(got).read_bytes() == b"hardlink-data"

    # Deleting the surviving session dir drops the index entry cleanly.
    assert store.delete_session_dir("sess_b") is True
    assert store.get_ref(ref.attachment_id) is None


def test_web_ui_fork_button_and_navigator_flows() -> None:
    out = run_web_module(
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const forked = [];\n"
        "const view = new TurnView(fakeDoc, 'task_1', 'main');\n"
        "view.onFork = (tid) => forked.push(tid);\n"
        "view.addUserLine('hello');\n"
        "view.settle({ text: 'world', terminal: true, finalized: true });\n"
        "const btn = view.root.querySelector('.turn-fork-btn');\n"
        "btn.onclick({ stopPropagation() {} });\n"
        "const notices = [];\n"
        "let navigated = '';\n"
        "let status = 409;\n"
        "const model = new ThreadListModel();\n"
        "const nav = new ThreadNavigator('web:p', {\n"
        "  doc: fakeDoc, model,\n"
        "  feed: { appendSystem: (m) => notices.push(m), turns: new Map(), activeTasks: new Set() },\n"
        "  api: async () => ({ ok: status === 200, status, json: async () => status === 200 ? { ok: true, thread_key: 'web:child', title: 'p (分支)' } : { ok: false, error: 'thread_busy' } }),\n"
        "  sidebar: { renderContainer() {} },\n"
        "  refresh: async () => {},\n"
        "});\n"
        "nav.navigate = (tk) => { navigated = tk; };\n"
        "await nav.forkThread('web:p');\n"
        "status = 200;\n"
        "await nav.forkThread('web:p', 'task_1');\n"
        "process.stdout.write(JSON.stringify({ forked, notices, navigated, btnText: btn.textContent }));"
    )
    assert out["forked"] == ["task_1"]
    assert out["btnText"] == "分叉"
    assert out["notices"] == ["当前会话正在输出，可先停止或从历史轮次分叉"]
    assert out["navigated"] == "web:child"


async def test_memory_and_blank_db_targets_fail_cleanly(tmp_path: Path) -> None:
    with pytest.raises(ForkNotFoundError):
        await asyncio.to_thread(prepare_fork, ":memory:", "web:none")

    ledger = NikaLedger(":memory:")
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_mem",
                source=IngressSource.WEB,
                thread_key="web:mem",
                prompt="内存会话",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.mark_task_running(dec.task.task_id)
        await ledger.append_output_event(
            thread_key="web:mem",
            task_id=dec.task.task_id,
            session_id=dec.task.session_id,
            specialist="main",
            kind="final",
            payload={"text": "ok"},
        )
        await ledger.settle_delivered(dec.task.task_id, "fm_mem", "ok")
        # No session_events table in this ledger-only :memory: DB; UI replay
        # tasks/output_events still fork atomically, while anchor surface is
        # absent so boundary validation rejects it cleanly.
        with pytest.raises(ForkBoundaryError):
            await fork_thread(ledger, None, None, thread_key="web:mem")
    finally:
        await ledger.close()


class _RealDispatchProvider:
    """Drives real NikaScheduler ingress -> message_peer -> RunQueue turns."""

    def __init__(self) -> None:
        self.turn_calls = 0

    async def complete(
        self,
        request: Any,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> Any:
        from nextloop import FinishReason, ModelResponse

        del attempt, cancel
        last_user = next(
            (
                str(m.content or "")
                for m in reversed(request.messages)
                if m.role == "user"
            ),
            "",
        )
        has_tool = request.messages[-1].role == "tool"
        if "主会话指令T1" in last_user:
            if not has_tool:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "call_real_dp1",
                            "message_peer",
                            json.dumps(
                                {
                                    "specialist": "coder",
                                    "message": "第一轮审查",
                                    "wait": True,
                                }
                            ),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                content="主会话T1最终回复", finish_reason=FinishReason.STOP
            )
        if "主会话指令T2" in last_user:
            if not has_tool:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "call_real_dp2",
                            "message_peer",
                            json.dumps(
                                {
                                    "specialist": "coder",
                                    "message": "第二轮审查",
                                    "wait": True,
                                }
                            ),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                content="主会话T2最终回复", finish_reason=FinishReason.STOP
            )
        if "第一轮审查" in last_user:
            return ModelResponse(
                content="coder第一轮真实结论", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            content="coder第二轮真实结论", finish_reason=FinishReason.STOP
        )


async def _run_real_dispatch_thread(
    tmp_path: Path, *, turns: int = 2
) -> tuple[_Env, str, list[Any]]:
    from nika.im.feishu import RecordedFeishuTransport
    from nika.runtime.delivery import SchedulerDeps
    from nika.runtime.scheduler import NikaScheduler
    from tests.support import load_integration_packs

    env = _make_env(tmp_path)
    runtime = NikaToolRuntime()
    packs = load_integration_packs(runtime)
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=env.ledger,
            store=env.store,
            provider=_RealDispatchProvider(),
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=OutputEventBus(env.ledger),
        )
    )
    tk = "web:real_dispatch"
    try:
        for i in range(1, turns + 1):
            await sched.ingest(
                IngressEnvelope(
                    event_id=f"ev_real_t{i}",
                    source=IngressSource.WEB,
                    thread_key=tk,
                    prompt=f"主会话指令T{i}",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
        tasks = await env.ledger.list_tasks_for_thread(tk)
        return env, tk, list(tasks)
    except BaseException:
        await sched.close()
        await env.close()
        raise
    finally:
        await sched.close()


async def test_real_dispatch_fork_copies_specialist_memory_and_tip_is_ingress(
    tmp_path: Path,
) -> None:
    """Regression BUG 1 & BUG 2: real message_peer input_id is origin_call_id."""
    env, tk, tasks = await _run_real_dispatch_thread(tmp_path, turns=2)
    try:
        ingress = [t for t in tasks if t.kind == TaskKind.INGRESS]
        dispatches = [t for t in tasks if t.kind == TaskKind.DISPATCH]
        assert len(ingress) == 2
        assert len(dispatches) == 2
        coder_sid = dispatches[0].session_id
        assert dispatches[0].origin_call_id
        env.ledger._conn.execute(
            "UPDATE tasks SET async_wait = 1, reply_delivered_at = '2026-01-01' "
            "WHERE task_id = ?",
            (dispatches[0].task_id,),
        )
        accepted = [
            e.payload.get("input_id")
            for e in await env.store.load_surface(coder_sid)
            if e.event_type == EventType.INPUT_ACCEPTED
        ]
        assert accepted == [
            dispatches[0].origin_call_id,
            dispatches[1].origin_call_id,
        ]

        # Regression: coder history must be copied and tip anchored on ingress.
        tip = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        child_thread = await env.ledger.get_thread(tip.thread_key)
        assert child_thread is not None
        assert child_thread.forked_from_task_id == ingress[1].task_id
        child_coder_sid = tip.session_map[coder_sid]
        coder_surface = await env.store.load_surface(child_coder_sid)
        coder_text = json.dumps(
            [e.payload for e in coder_surface], ensure_ascii=False
        )
        assert "coder第一轮真实结论" in coder_text
        assert "coder第二轮真实结论" in coder_text
        assert max(e.turn for e in coder_surface) == 2

        # Main's final output events are never sliced mid-turn.
        child_tasks = await env.ledger.list_tasks_for_thread(tip.thread_key)
        assert all(not t.async_wait for t in child_tasks)
        assert all(t.reply_delivered_at is None for t in child_tasks)
        child_main_t2 = next(
            t for t in child_tasks if t.prompt == "主会话指令T2"
        )
        t2_events = await env.ledger.list_output_events_for_tasks(
            tip.thread_key, [child_main_t2.task_id]
        )
        assert any(
            e.kind == "final"
            and "主会话T2最终回复" in str(e.payload.get("text"))
            for e in t2_events
        )

        # Historical fork at main turn 1 keeps coder turn 1 only.
        hist = await fork_thread(
            env.ledger,
            env.store,
            None,
            thread_key=tk,
            anchor_task_id=ingress[0].task_id,
        )
        hist_coder = await env.store.load_surface(hist.session_map[coder_sid])
        hist_text = json.dumps(
            [e.payload for e in hist_coder], ensure_ascii=False
        )
        assert "coder第一轮真实结论" in hist_text
        assert "coder第二轮真实结论" not in hist_text
    finally:
        await env.close()


async def test_child_card_anchor_rejected_and_never_slices_parent(
    tmp_path: Path,
) -> None:
    """Regression: child consult anchors must not slice the parent turn."""
    from nextloop import FinishReason, ModelResponse

    from nika.im.feishu import RecordedFeishuTransport
    from nika.runtime.delivery import SchedulerDeps
    from nika.runtime.scheduler import NikaScheduler
    from tests.support import load_integration_packs

    class _ConsultProvider:
        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> Any:
            del attempt, cancel
            if request.messages[-1].role == "tool":
                return ModelResponse(
                    content="盲审后主会话最终回复",
                    finish_reason=FinishReason.STOP,
                )
            last_user = next(
                (
                    str(m.content or "")
                    for m in reversed(request.messages)
                    if m.role == "user"
                ),
                "",
            )
            if "请盲审方案" in last_user:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "call_consult_1",
                            "consult_peer",
                            json.dumps(
                                {
                                    "specialist": "coder",
                                    "artifact": "方案正文",
                                    "question": "有风险吗",
                                }
                            ),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                content="盲审意见：无问题", finish_reason=FinishReason.STOP
            )

    env = _make_env(tmp_path)
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=env.ledger,
            store=env.store,
            provider=_ConsultProvider(),
            runtime=runtime,
            packs=load_integration_packs(runtime),
            feishu_transport=RecordedFeishuTransport(),
            event_bus=OutputEventBus(env.ledger),
        )
    )
    tk = "web:real_consult"
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="ev_consult_main",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt="请盲审方案",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        tasks = await env.ledger.list_tasks_for_thread(tk)
        consult = next(t for t in tasks if t.kind == TaskKind.CONSULT)
        ingress = next(t for t in tasks if t.kind == TaskKind.INGRESS)

        # Old code anchored on consult and cut main's output_events mid-turn.
        with pytest.raises(ForkBoundaryError, match="top_level"):
            await fork_thread(
                env.ledger,
                env.store,
                None,
                thread_key=tk,
                anchor_task_id=consult.task_id,
            )

        tip = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        assert tip.anchor_task_id == ingress.task_id
        child_tasks = await env.ledger.list_tasks_for_thread(tip.thread_key)
        child_ingress = next(
            t for t in child_tasks if t.kind == TaskKind.INGRESS
        )
        evs = await env.ledger.list_output_events_for_tasks(
            tip.thread_key, [child_ingress.task_id]
        )
        assert any(
            e.kind == "final"
            and "盲审后主会话最终回复" in str(e.payload.get("text"))
            for e in evs
        )
        consult_surface = await env.store.load_surface(
            tip.session_map[consult.session_id]
        )
        assert "盲审意见：无问题" in json.dumps(
            [e.payload for e in consult_surface], ensure_ascii=False
        )
    finally:
        await sched.close()
        await env.close()


def test_ui_fork_button_rendered_only_on_top_level_ingress_turns() -> None:
    """Regression BUG 2 (UI): dispatch/consult cards carry no Fork button."""
    out = run_web_module(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory([\n"
        "  { task_id: 't_in', session_id: 's1', kind: 'ingress', specialist: 'main', prompt: 'hi', status: 'done' },\n"
        "  { task_id: 't_dp', session_id: 's2', kind: 'dispatch', specialist: 'coder', prompt: 'dp', status: 'done' },\n"
        "  { task_id: 't_cs', session_id: 's3', kind: 'consult', specialist: 'eval', prompt: 'cs', status: 'done' },\n"
        "], [\n"
        "  { seq: 1, task_id: 't_in', session_id: 's1', specialist: 'main', kind: 'final', payload: { text: 'ok' } },\n"
        "  { seq: 2, task_id: 't_dp', session_id: 's2', specialist: 'coder', kind: 'agent_report', payload: { text: 'dp ok' } },\n"
        "  { seq: 3, task_id: 't_cs', session_id: 's3', specialist: 'eval', kind: 'agent_report', payload: { text: 'cs ok' } },\n"
        "]);\n"
        "const hasBtn = (id) => Boolean(feed.turns.get(id).root.querySelector('.turn-fork-btn'));\n"
        "process.stdout.write(JSON.stringify({ ingress: hasBtn('t_in'), dispatch: hasBtn('t_dp'), consult: hasBtn('t_cs') }));"
    )
    assert out == {"ingress": True, "dispatch": False, "consult": False}


async def test_idempotency_key_replay_validates_anchor_and_never_500(
    tmp_path: Path,
) -> None:
    """Regression BUG 3: same key with different anchor -> 400, never 500."""
    env = _make_env(tmp_path)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            event_bus=OutputEventBus(env.ledger),
            auth=auth,
            ledger=env.ledger,
        )
    )
    tk = "web:idem_anchor"
    try:
        t1, _, _ = await _seed_ingress_turn(env, tk, 1, prompt="锚点一")
        t2, _, _ = await _seed_ingress_turn(env, tk, 2, prompt="锚点二")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            url = f"/api/threads/{tk}/fork"
            first = await client.post(
                url, json={"anchor_task_id": t1, "idempotency_key": "k-anchor"}
            )
            assert first.status_code == 200
            child_tk = first.json()["thread_key"]

            # Regression: mismatched anchor reuse must return 400, never 500.
            conflict = await client.post(
                url, json={"anchor_task_id": t2, "idempotency_key": "k-anchor"}
            )
            assert conflict.status_code == 400
            assert conflict.json()["error"] == "idempotency_key_conflict"

            # Same anchor replays cleanly even after parent advances/purges.
            await _seed_ingress_turn(env, tk, 3, prompt="锚点三")
            await env.ledger.archive_thread(tk)
            await env.ledger.mark_thread_dreamed(tk)
            await env.ledger.mark_thread_exported(tk)
            await purge_eligible_threads(env.ledger, env.store)
            replay = await client.post(
                url, json={"anchor_task_id": t1, "idempotency_key": "k-anchor"}
            )
            assert replay.status_code == 200
            assert replay.json()["thread_key"] == child_tk
    finally:
        await env.close()


async def test_attachment_clone_partial_failure_keeps_original_and_retry_heals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression BUG 4: stage links pre-commit; failed clones keep old path."""
    import os
    import shutil

    env = _make_env(tmp_path)
    tk = "web:att_partial"
    try:
        ref_ok = env.attachments.save_bytes(
            tk, "ok.txt", "text/plain", b"ok-data"
        )
        ref_bad = env.attachments.save_bytes(
            tk, "bad.txt", "text/plain", b"bad-data"
        )
        prompt = "两个附件\n\n" + format_attachments_block([ref_ok, ref_bad])
        await _seed_ingress_turn(env, tk, 1, prompt=prompt)

        real_link = os.link
        real_copy = shutil.copy2

        def _flaky_link(src: Any, dst: Any) -> None:
            if "bad.txt" in str(src):
                raise OSError("simulated link failure")
            real_link(src, dst)

        def _flaky_copy(src: Any, dst: Any) -> str:
            if "bad.txt" in str(src):
                raise OSError("simulated copy failure")
            return str(real_copy(src, dst))

        monkeypatch.setattr(os, "link", _flaky_link)
        monkeypatch.setattr(shutil, "copy2", _flaky_copy)
        res = await fork_thread(
            env.ledger,
            env.store,
            env.attachments,
            thread_key=tk,
            idempotency_key="att-heal",
        )
        parent_task = (await env.ledger.list_tasks_for_thread(tk))[0]
        child_sid = res.session_map[parent_task.session_id]
        child_task = (await env.ledger.list_tasks_for_thread(res.thread_key))[0]
        ok_new = env.attachments.planned_clone_path(ref_ok, child_sid)
        assert child_task.session_id == child_sid
        assert f"path={ok_new}" in child_task.prompt
        # Failed clone must NOT rewrite path= to a non-existent file.
        assert f"path={ref_bad.local_path}" in child_task.prompt
        assert (env.attachments.root / ok_new).read_bytes() == b"ok-data"

        # Remove the staged link, restore link(), then retry same key: heals!
        (env.attachments.root / ok_new).unlink()
        (env.attachments.root / f"{ok_new}.meta.json").unlink()
        monkeypatch.setattr(os, "link", real_link)
        monkeypatch.setattr(shutil, "copy2", real_copy)
        replay = await fork_thread(
            env.ledger,
            env.store,
            env.attachments,
            thread_key=tk,
            idempotency_key="att-heal",
        )
        assert replay.reused is True
        assert replay.thread_key == res.thread_key
        surviving = env.attachments.get_ref(ref_ok.attachment_id)
        assert surviving is not None
        assert (
            env.attachments.resolve_path(surviving).read_bytes() == b"ok-data"
        )
    finally:
        await env.close()


async def test_session_ctl_fork_clones_attachments_and_survives_parent_purge(
    tmp_path: Path,
) -> None:
    """Regression BUG 4: session_ctl fork receives AttachmentStore."""
    env = _make_env(tmp_path)
    runtime = NikaToolRuntime()
    register_session_tools(runtime, env.store, env.ledger, env.attachments)
    tk = "web:ctl_att"
    try:
        ref = env.attachments.save_bytes(
            tk, "spec.md", "text/markdown", b"# spec"
        )
        prompt = "读一下规格\n\n" + format_attachments_block([ref])
        await _seed_ingress_turn(env, tk, 1, prompt=prompt)
        task = (await env.ledger.list_tasks_for_thread(tk))[0]
        out = await runtime.execute(
            ToolCall(call_id="c_att", name="session_ctl", arguments="{}"),
            {"action": "fork", "title": "带附件分支"},
            session_id=task.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed) and not out.is_error
        m = re.search(r"thread_key=(\S+)", out.content)
        assert m is not None
        child_tk = m.group(1)

        await env.ledger.archive_thread(tk)
        await env.ledger.mark_thread_dreamed(tk)
        await env.ledger.mark_thread_exported(tk)
        await purge_eligible_threads(env.ledger, env.store, env.attachments)
        surviving = env.attachments.get_ref(ref.attachment_id)
        assert surviving is not None
        assert env.attachments.resolve_path(surviving).read_bytes() == b"# spec"
        assert child_tk.startswith("web:")
    finally:
        await env.close()


async def test_unmatched_input_id_falls_back_to_causal_turn_order(
    tmp_path: Path,
) -> None:
    """Resident sessions with non-standard input_ids are never silently emptied."""
    env = _make_env(tmp_path)
    tk = "web:causal_fallback"
    try:
        t_main, _, _ = await _seed_ingress_turn(env, tk, 1, prompt="主会话一轮")
        child = await env.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=t_main,
                origin_event_id=None,
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=0,
                prompt="遗留派单任务",
            )
        )
        await env.ledger.mark_task_running(child.task_id)
        await _run_session_turn(
            env,
            child.session_id,
            1,
            input_id="legacy_custom_input",
            prompt="遗留派单任务",
            reply="coder遗留回复",
        )
        await env.ledger.append_output_event(
            thread_key=tk,
            task_id=child.task_id,
            session_id=child.session_id,
            specialist="coder",
            kind="final",
            payload={"text": "coder遗留回复"},
        )
        await env.ledger.settle_delivered(
            child.task_id, "fm_leg", "coder遗留回复"
        )
        # Bump main settle time so the child is inside main's causal window.
        await env.ledger.set_task_status(t_main, TaskStatus.DONE)

        res = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        coder_surface = await env.store.load_surface(
            res.session_map[child.session_id]
        )
        assert "coder遗留回复" in json.dumps(
            [e.payload for e in coder_surface], ensure_ascii=False
        )
    finally:
        await env.close()


async def test_daemon_assembly_injects_attachment_store_into_session_ctl(
    tmp_path: Path,
) -> None:
    """Production _assemble_serve_tool_runtime wires AttachmentStore into session_ctl."""
    from nika.config import WorkspaceConfig, load_nika_config
    from nika.daemon.assembly import _assemble_serve_tool_runtime
    from nika.workspace.extensions import FilesystemExtensionEngine
    from tests.support import write_minimal_config

    env = _make_env(tmp_path)
    cfg_path = tmp_path / "config.toml"
    write_minimal_config(cfg_path, tmp_path, db_path=env.db_path)
    cfg = replace(
        load_nika_config(cfg_path),
        workspace=WorkspaceConfig(
            roots=(tmp_path,), scratch_root=tmp_path / "scratch"
        ),
    )
    async with httpx.AsyncClient() as http_client:
        runtime = _assemble_serve_tool_runtime(
            cfg=cfg,
            store=env.store,
            ledger=env.ledger,
            wiki_registry=None,
            extension_engine=FilesystemExtensionEngine(tmp_path / "ext"),
            env={},
            callback_http=http_client,
            lark_cli_available=False,
        )
    try:
        ref = env.attachments.save_bytes(
            "web:daemon_att", "d.txt", "text/plain", b"daemon-wired"
        )
        prompt = "守护进程分叉\n\n" + format_attachments_block([ref])
        await _seed_ingress_turn(env, "web:daemon_att", 1, prompt=prompt)
        task = (await env.ledger.list_tasks_for_thread("web:daemon_att"))[0]
        out = await runtime.execute(
            ToolCall(call_id="c_dm", name="session_ctl", arguments="{}"),
            {"action": "fork"},
            session_id=task.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed) and not out.is_error

        await env.ledger.archive_thread("web:daemon_att")
        await env.ledger.mark_thread_dreamed("web:daemon_att")
        await env.ledger.mark_thread_exported("web:daemon_att")
        await purge_eligible_threads(env.ledger, env.store, env.attachments)
        surviving = env.attachments.get_ref(ref.attachment_id)
        assert surviving is not None
        assert (
            env.attachments.resolve_path(surviving).read_bytes()
            == b"daemon-wired"
        )
    finally:
        await env.close()


async def test_earlier_detached_turn_keeps_late_settled_children_at_later_anchor(
    tmp_path: Path,
) -> None:
    """Regression: Turn-1 async child settling after Turn-1 must survive fork at Turn 2."""
    from datetime import UTC, datetime, timedelta

    env = _make_env(tmp_path)
    tk = "web:detached_t1"
    base = datetime.now(UTC)
    try:
        t1, _, _ = await _seed_ingress_turn(env, tk, 1, prompt="异步第一轮")
        env.ledger._conn.execute(
            "UPDATE tasks SET report_status = 'dispatched', "
            "updated_at = ? WHERE task_id = ?",
            ((base + timedelta(minutes=1)).isoformat(), t1),
        )
        child = await env.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=t1,
                origin_event_id=t1,
                origin_call_id="op_async_t1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=0,
                prompt="异步审查第一轮",
                async_wait=True,
            )
        )
        await env.ledger.mark_task_running(child.task_id)
        await _run_session_turn(
            env,
            child.session_id,
            1,
            input_id="op_async_t1",
            prompt="异步审查第一轮",
            reply="coder异步T1结论",
        )
        await env.ledger.append_output_event(
            thread_key=tk,
            task_id=child.task_id,
            session_id=child.session_id,
            specialist="coder",
            kind="final",
            payload={"text": "coder异步T1结论"},
        )
        await env.ledger.settle_delivered(
            child.task_id, "fm_async_1", "coder异步T1结论"
        )
        # Child settles at 10:02, after Turn 1 settled at 10:00.
        env.ledger._conn.execute(
            "UPDATE tasks SET updated_at = ? WHERE task_id = ?",
            ((base + timedelta(minutes=2)).isoformat(), child.task_id),
        )
        t2, _, _ = await _seed_ingress_turn(env, tk, 2, prompt="第二轮10点05")
        env.ledger._conn.execute(
            "UPDATE tasks SET updated_at = ? WHERE task_id = ?",
            ((base + timedelta(minutes=5)).isoformat(), t2),
        )

        res = await fork_thread(
            env.ledger, env.store, None, thread_key=tk, anchor_task_id=t2
        )
        child_tasks = await env.ledger.list_tasks_for_thread(res.thread_key)
        prompts = [t.prompt for t in child_tasks]
        assert "异步审查第一轮" in prompts
        assert "第二轮10点05" in prompts
        coder_surface = await env.store.load_surface(
            res.session_map[child.session_id]
        )
        assert "coder异步T1结论" in json.dumps(
            [e.payload for e in coder_surface], ensure_ascii=False
        )
    finally:
        await env.close()


async def test_consult_only_non_anchor_session_with_unmatched_input_id_forks(
    tmp_path: Path,
) -> None:
    """Regression: consult-only non-anchor session must not abort fork with 422."""
    env = _make_env(tmp_path)
    tk = "web:consult_only_fallback"
    try:
        t_main, _, _ = await _seed_ingress_turn(
            env, tk, 1, prompt="主会话正常轮次", settle=False
        )
        consult = await env.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=t_main,
                origin_event_id=t_main,
                origin_call_id="op_c_only",
                thread_key=tk,
                kind=TaskKind.CONSULT,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="盲审一下这段代码",
            )
        )
        await env.ledger.mark_task_running(consult.task_id)
        await _run_session_turn(
            env,
            consult.session_id,
            1,
            input_id="legacy_unmatched_consult_input",
            prompt="盲审一下这段代码",
            reply="盲审结论：没问题",
        )
        await env.ledger.settle_delivered(
            consult.task_id, "fm_c", "盲审结论：没问题"
        )
        await env.ledger.settle_delivered(t_main, "fm_m", "主会话回复")

        res = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        consult_surface = await env.store.load_surface(
            res.session_map[consult.session_id]
        )
        assert "盲审结论：没问题" in json.dumps(
            [e.payload for e in consult_surface], ensure_ascii=False
        )

        # A consult-only session with an unpaired turn also must not 422;
        # it simply starts empty in the fork.
        tk_dirty = "web:consult_only_dirty"
        t_m2, _, _ = await _seed_ingress_turn(
            env, tk_dirty, 1, prompt="主会话第二轮", settle=False
        )
        c2 = await env.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=t_m2,
                origin_event_id=t_m2,
                origin_call_id="op_c_dirty",
                thread_key=tk_dirty,
                kind=TaskKind.CONSULT,
                specialist=SpecialistId.EVAL,
                depth=1,
                prompt="盲审中断场景",
            )
        )
        await env.ledger.mark_task_running(c2.task_id)
        call = ToolCall(
            call_id="cd", name="bash", arguments="{}", operation_id="od"
        )
        await _run_session_turn(
            env,
            c2.session_id,
            1,
            input_id="unmatched_dirty_consult",
            prompt="盲审中断场景",
            reply="",
            extra_after_assistant=[
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={"message": _msg("assistant", calls=(call,))},
                )
            ],
        )
        await env.ledger.set_task_status(c2.task_id, TaskStatus.INTERRUPTED)
        await env.ledger.settle_delivered(t_m2, "fm_m2", "主会话第二轮回复")
        res2 = await fork_thread(
            env.ledger, env.store, None, thread_key=tk_dirty
        )
        assert (
            await env.store.load_recovery(res2.session_map[c2.session_id]) == ()
        )
    finally:
        await env.close()


async def test_concurrent_same_key_attachment_fork_leaves_no_orphan_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: loser of same-key race must clean up its staged attachment dir."""
    import threading

    import nika.runtime.fork_ops as fork_mod

    env = _make_env(tmp_path)
    tk = "web:att_race"
    barrier = threading.Barrier(2)
    real_commit = fork_mod.commit_fork

    def _synced_commit(*args: Any, **kwargs: Any) -> Any:
        barrier.wait(timeout=10)
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(fork_mod, "commit_fork", _synced_commit)
    try:
        ref = env.attachments.save_bytes(
            tk, "race.txt", "text/plain", b"race-data"
        )
        prompt = "并发附件分叉\n\n" + format_attachments_block([ref])
        await _seed_ingress_turn(env, tk, 1, prompt=prompt)

        r1, r2 = await asyncio.gather(
            fork_thread(
                env.ledger,
                env.store,
                env.attachments,
                thread_key=tk,
                idempotency_key="race-same-key",
            ),
            fork_thread(
                env.ledger,
                env.store,
                env.attachments,
                thread_key=tk,
                idempotency_key="race-same-key",
            ),
        )
        assert r1.thread_key == r2.thread_key
        assert {r1.reused, r2.reused} == {True, False}
        dirs = sorted(p for p in env.attachments.root.iterdir() if p.is_dir())
        # Exactly one parent dir and one winning child dir — no orphan stage dir.
        assert len(dirs) == 2, [d.name for d in dirs]
        surviving = env.attachments.get_ref(ref.attachment_id)
        assert surviving is not None
        assert (
            env.attachments.resolve_path(surviving).read_bytes() == b"race-data"
        )
    finally:
        await env.close()


async def test_idempotent_replay_preserves_multispecialist_session_map(
    tmp_path: Path,
) -> None:
    """Replayed forks map every specialist session exactly like first commit."""
    env, tk, tasks = await _run_real_dispatch_thread(tmp_path, turns=1)
    try:
        first = await fork_thread(
            env.ledger,
            env.store,
            None,
            thread_key=tk,
            idempotency_key="replay-map",
        )
        replay = await fork_thread(
            env.ledger,
            env.store,
            None,
            thread_key=tk,
            idempotency_key="replay-map",
        )
        assert replay.reused is True
        assert replay.session_map == first.session_map
        assert set(replay.session_map) == {t.session_id for t in tasks}
    finally:
        await env.close()


async def _seed_detached_handoff_timeline(
    env: _Env, tk: str, *, settle_user_t2: bool = True
) -> dict[str, Any]:
    """Detached T1 -> coder -> handoff main T2 -> user T2 with ordered timestamps."""
    from datetime import UTC, datetime, timedelta

    base = datetime.now(UTC)

    def ts(mins: float) -> str:
        return (base + timedelta(minutes=mins)).isoformat()

    t1, main_sid, _ = await _seed_ingress_turn(env, tk, 1, prompt="主会话T1")
    env.ledger._conn.execute(
        "UPDATE tasks SET report_status = 'dispatched', "
        "updated_at = ? WHERE task_id = ?",
        (ts(1), t1),
    )
    coder_child = await env.ledger.create_child_task(
        ChildTaskSpec(
            parent_task_id=t1,
            origin_event_id=t1,
            origin_call_id="op_detached_t1",
            thread_key=tk,
            kind=TaskKind.DISPATCH,
            specialist=SpecialistId.CODER,
            depth=0,
            prompt="异步审查T1",
            async_wait=True,
        )
    )
    await env.ledger.mark_task_running(coder_child.task_id)
    await _run_session_turn(
        env,
        coder_child.session_id,
        1,
        input_id="op_detached_t1",
        prompt="异步审查T1",
        reply="coder异步回复10点02",
    )
    await env.ledger.append_output_event(
        thread_key=tk,
        task_id=coder_child.task_id,
        session_id=coder_child.session_id,
        specialist="coder",
        kind="final",
        payload={"text": "coder异步回复10点02"},
    )
    await env.ledger.record_report(
        coder_child.task_id,
        ReportStatus.HANDOFF,
        "转交主会话",
        handoff_target="main",
    )
    await env.ledger.settle_delivered(
        coder_child.task_id, "fm_c1", "coder异步回复10点02"
    )
    env.ledger._conn.execute(
        "UPDATE tasks SET updated_at = ? WHERE task_id = ?",
        (ts(2), coder_child.task_id),
    )

    # Real ledger handoff helper creates the grandchild task on main's session.
    handoff_tid = await env.ledger._locked(
        lambda: env.ledger._insert_handoff_child_locked(coder_child, ts(2.5))
    )
    await env.ledger.mark_task_running(handoff_tid)
    await _run_session_turn(
        env,
        main_sid,
        2,
        input_id=f"handoff_{coder_child.task_id}",
        prompt="主会话T1",
        reply="handoff后主会话第二轮回复10点03",
    )
    await env.ledger.append_output_event(
        thread_key=tk,
        task_id=handoff_tid,
        session_id=main_sid,
        specialist="main",
        kind="final",
        payload={"text": "handoff后主会话第二轮回复10点03"},
    )
    await env.ledger.settle_delivered(
        handoff_tid, "fm_h2", "handoff后主会话第二轮回复10点03"
    )
    env.ledger._conn.execute(
        "UPDATE tasks SET updated_at = ? WHERE task_id = ?",
        (ts(3), handoff_tid),
    )

    dec2 = await env.ledger.accept_ingress(
        IngressEnvelope(
            event_id="ev_user_t2",
            source=IngressSource.WEB,
            thread_key=tk,
            prompt="用户第二轮10点05",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec2.task is not None
    t2 = dec2.task.task_id
    await env.ledger.mark_task_running(t2)
    await _run_session_turn(
        env,
        main_sid,
        3,
        input_id="ev_user_t2",
        prompt="用户第二轮10点05",
        reply="用户T2回复10点05",
    )
    await env.ledger.append_output_event(
        thread_key=tk,
        task_id=t2,
        session_id=main_sid,
        specialist="main",
        kind="final",
        payload={"text": "用户T2回复10点05"},
    )
    if settle_user_t2:
        await env.ledger.settle_delivered(t2, "fm_u2", "用户T2回复10点05")
        env.ledger._conn.execute(
            "UPDATE tasks SET updated_at = ? WHERE task_id = ?",
            (ts(5), t2),
        )
    return {
        "t1": t1,
        "t2": t2,
        "main_sid": main_sid,
        "coder_sid": coder_child.session_id,
    }


async def test_historical_anchor_excludes_future_async_handoff_turns(
    tmp_path: Path,
) -> None:
    """Explicit fork at Turn 1 must not leak 10:02/10:03 async+handoff turns (I-1)."""
    env = _make_env(tmp_path)
    tk = "web:hist_handoff"
    try:
        ids = await _seed_detached_handoff_timeline(env, tk)

        at_t1 = await fork_thread(
            env.ledger, env.store, None, thread_key=tk, anchor_task_id=ids["t1"]
        )
        t1_tasks = await env.ledger.list_tasks_for_thread(at_t1.thread_key)
        assert [t.prompt for t in t1_tasks] == ["主会话T1"]
        surface_t1 = await env.store.load_surface(
            at_t1.session_map[ids["main_sid"]]
        )
        text_t1 = json.dumps(
            [e.payload for e in surface_t1], ensure_ascii=False
        )
        assert max(e.turn for e in surface_t1) == 1
        assert "handoff后主会话第二轮回复" not in text_t1
        assert "用户T2回复" not in text_t1
        assert ids["coder_sid"] not in at_t1.session_map

        at_t2 = await fork_thread(
            env.ledger, env.store, None, thread_key=tk, anchor_task_id=ids["t2"]
        )
        surface_t2 = await env.store.load_surface(
            at_t2.session_map[ids["main_sid"]]
        )
        text_t2 = json.dumps(
            [e.payload for e in surface_t2], ensure_ascii=False
        )
        assert "handoff后主会话第二轮回复10点03" in text_t2
        assert "用户T2回复10点05" in text_t2
        coder_at_t2 = await env.store.load_surface(
            at_t2.session_map[ids["coder_sid"]]
        )
        assert "coder异步回复10点02" in json.dumps(
            [e.payload for e in coder_at_t2], ensure_ascii=False
        )

        tip = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        tip_surface = await env.store.load_surface(
            tip.session_map[ids["main_sid"]]
        )
        text_tip = json.dumps(
            [e.payload for e in tip_surface], ensure_ascii=False
        )
        assert "handoff后主会话第二轮回复10点03" in text_tip
        assert "用户T2回复10点05" in text_tip
    finally:
        await env.close()


async def test_session_ctl_fork_anchors_top_level_turn_after_async_handoff(
    tmp_path: Path,
) -> None:
    """session_ctl fork mid-Turn-2 must anchor on ingress Turn 1, not handoff child."""
    env = _make_env(tmp_path)
    runtime = NikaToolRuntime()
    register_session_tools(runtime, env.store, env.ledger)
    tk = "web:ctl_handoff"
    try:
        ids = await _seed_detached_handoff_timeline(
            env, tk, settle_user_t2=False
        )
        out = await runtime.execute(
            ToolCall(call_id="c_ho", name="session_ctl", arguments="{}"),
            {"action": "fork"},
            session_id=ids["main_sid"],
            turn=3,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed)
        assert not out.is_error, out.content
        m = re.search(r"thread_key=(\S+)", out.content)
        assert m is not None
        child_thread = await env.ledger.get_thread(m.group(1))
        assert child_thread is not None
        assert child_thread.forked_from_task_id == ids["t1"]
    finally:
        await env.close()


async def test_fork_inherits_source_thread_group_id(tmp_path: Path) -> None:
    """Forking a grouped thread keeps the branch in the same sidebar group."""
    env = _make_env(tmp_path)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            event_bus=OutputEventBus(env.ledger),
            auth=auth,
            ledger=env.ledger,
        )
    )
    tk = "web:grouped_parent"
    try:
        await _seed_ingress_turn(env, tk, 1, prompt="分组里的会话")
        group = await env.ledger.create_thread_group("项目A")
        assert await env.ledger.set_thread_group(tk, group.group_id)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            resp = await client.post(f"/api/threads/{tk}/fork", json={})
            assert resp.status_code == 200
            body = resp.json()
            assert body["group_id"] == group.group_id
            listed = (
                await client.get(
                    "/api/threads", params={"group_id": group.group_id}
                )
            ).json()["threads"]
            by_key = {t["thread_key"]: t for t in listed}
            assert set(by_key) == {tk, body["thread_key"]}
            assert by_key[body["thread_key"]]["forked_from_thread_key"] == tk
            assert by_key[body["thread_key"]]["group_id"] == group.group_id

        child = await env.ledger.get_thread(body["thread_key"])
        assert child is not None
        assert child.group_id == group.group_id
        assert child.forked_from_thread_key == tk

        # Dissolving the group sets both parent and child group_id to NULL.
        assert await env.ledger.delete_thread_group(group.group_id)
        after = await env.ledger.get_thread(body["thread_key"])
        assert after is not None and after.group_id is None
    finally:
        await env.close()


def test_group_context_menu_includes_fork_action() -> None:
    out = run_web_module(
        f"import {{ GroupMenuController }} from '{_STATIC}group_menu.js';\n"
        "const overlay = new FakeEl();\n"
        "const card = new FakeEl();\n"
        "overlay.classList.add('hidden');\n"
        "els.groupMenuOverlay = overlay;\n"
        "els.groupMenuCard = card;\n"
        "const forked = [];\n"
        "const menu = new GroupMenuController(fakeDoc, {\n"
        "  getGroups: () => [{ group_id: 'g1', name: '项目A' }],\n"
        "  getThreadGroup: () => 'g1',\n"
        "  onForkThread: (tk) => forked.push(tk),\n"
        "});\n"
        "menu.openForThread('web:g', null, null);\n"
        "const labels = menu.items.map((el) => el.textContent);\n"
        "const forkItem = menu.items.find((el) => el.textContent === '分叉会话');\n"
        "forkItem.onclick({ stopPropagation() {} });\n"
        "process.stdout.write(JSON.stringify({ labels, forked }));"
    )
    assert "重命名会话" in out["labels"]
    assert "分叉会话" in out["labels"]
    assert "移出分组" in out["labels"]
    assert out["forked"] == ["web:g"]


async def test_fork_remaps_structured_read_tool_calls_and_summary_variants(
    tmp_path: Path,
) -> None:
    env = _make_env(tmp_path)
    tk = "web:fork-read-remap"
    try:
        big = "SECRET_LINE_PAYLOAD\n" * 600
        tid, sid, paged_eid = await _seed_ingress_turn(
            env, tk, 1, prompt="第一轮", tool_output=big
        )
        assert paged_eid is not None
        args_json = json.dumps(
            {"event_id": paged_eid, "offset": 0, "limit": 2048}
        )
        summary_txt = (
            f"单引号 read_tool_result(event_id='{paged_eid}') "
            f'带空格 read_tool_result(event_id = "{paged_eid}") '
            '无关变量 const x = { event_id: "ev_unrelated_123" };'
        )
        epoch, seq, _ = await env.store.attach_writer(sid)
        call = ToolCall(
            "c_read_1",
            "read_tool_result",
            args_json,
            operation_id="op_read_1",
        )
        await env.store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    2,
                    0,
                    payload={
                        "input_id": "ev_in_turn2_read",
                        "content": "第二轮读取结果",
                    },
                ),
                NewEvent(EventType.TURN_START, 2, 0),
                NewEvent(EventType.STEP_START, 2, 1),
                NewEvent(
                    EventType.USER_MESSAGE,
                    2,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": "ev_in_turn2_read",
                        "message": _msg("user", "第二轮读取结果"),
                    },
                ),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    2,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={"message": _msg("assistant", calls=(call,))},
                ),
                NewEvent(
                    EventType.TOOL_CALL,
                    2,
                    1,
                    payload={
                        "call_id": "c_read_1",
                        "operation_id": "op_read_1",
                        "name": "read_tool_result",
                        "arguments": args_json,
                        "resources": [],
                    },
                ),
                NewEvent(
                    EventType.STEP_END, 2, 1, payload={"status": "next_step"}
                ),
                NewEvent(EventType.STEP_START, 2, 2),
                outcome_event(call, Completed("page body"), turn=2, step=2),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    2,
                    2,
                    surface_op=SurfaceOp.APPEND,
                    payload={"message": _msg("assistant", summary_txt)},
                ),
                NewEvent(
                    EventType.FINAL_MESSAGE,
                    2,
                    2,
                    payload={
                        "final_message_id": "fm_2",
                        "content": summary_txt,
                    },
                ),
                NewEvent(
                    EventType.STEP_END, 2, 2, payload={"status": "finalize"}
                ),
                NewEvent(
                    EventType.TURN_END,
                    2,
                    2,
                    payload={"status": "succeeded", "final_message_id": "fm_2"},
                ),
            ],
        )
        dec2 = await env.ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_in_turn2_read",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt="第二轮读取结果",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec2.task is not None
        await env.ledger.mark_task_running(dec2.task.task_id)
        await env.ledger.settle_delivered(
            dec2.task.task_id, "fm_turn2", summary_txt
        )
        res = await fork_thread(env.ledger, env.store, None, thread_key=tk)
        child_sid = res.session_map[sid]
        with sqlite3.connect(env.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT seq, turn, event_type, payload_json FROM session_events "
                "WHERE session_id = ? ORDER BY seq ASC",
                (child_sid,),
            ).fetchall()
        events = [
            SimpleEvent(
                event_type=str(r["event_type"]),
                payload=json.loads(r["payload_json"]),
            )
            for r in rows
        ]
        tool_call_ev = next(
            (
                e
                for e in events
                if e.event_type == EventType.TOOL_CALL.value
                and e.payload.get("name") == "read_tool_result"
            ),
            None,
        )
        assert tool_call_ev is not None, (
            len(events),
            [(r["turn"], r["event_type"]) for r in rows[-12:]],
        )
        remapped_args = json.loads(tool_call_ev.payload["arguments"])
        new_eid = remapped_args["event_id"]
        assert new_eid != paged_eid
        reader = _read_handler(env.store)
        ctx = ToolContext(
            session_id=child_sid, turn=3, step=1, cancel=asyncio.Event()
        )
        page = await reader(remapped_args, ctx)
        assert page.is_error is False
        assert "SECRET_LINE_PAYLOAD" in page.content

        asst_texts = [
            str(e.payload["message"]["content"])
            for e in events
            if e.event_type == EventType.ASSISTANT_MESSAGE.value
            and e.payload.get("message", {}).get("content")
        ]
        joined = "\n".join(asst_texts)
        assert f"read_tool_result(event_id='{new_eid}')" in joined
        assert f'read_tool_result(event_id = "{new_eid}")' in joined
        assert 'const x = { event_id: "ev_unrelated_123" };' in joined
        assert paged_eid not in joined

        # Assistant message tool_calls arguments are remapped too.
        asst_call_ev = next(
            e
            for e in events
            if e.event_type == EventType.ASSISTANT_MESSAGE.value
            and e.payload.get("message", {}).get("tool_calls")
            and e.payload["message"]["tool_calls"][0].get("name")
            == "read_tool_result"
        )
        ac_args = json.loads(
            asst_call_ev.payload["message"]["tool_calls"][0]["arguments"]
        )
        assert ac_args["event_id"] == new_eid
    finally:
        await env.close()
